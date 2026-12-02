import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { HttpStatusError, isRetryableError, NetworkError } from './http';
import { createLambdaProxyHttpClient, ProxyInvoke, ProxyRejectedError } from './http-lambda-proxy';

const API_URL = 'https://data.judicial.gov.tw/jdg/api/JDoc';
const FILE_URL = 'https://opendata.judicial.gov.tw/api/FilesetLists/123/file';
const PRESIGNED_URL = 'https://bucket.s3.ap-east-2.amazonaws.com/downloads/key?X-Amz-Signature=presigned-secret';

let tempDir: string;

beforeAll(async () => {
    tempDir = await fs.promises.mkdtemp(path.join(os.tmpdir(), 'http-lambda-proxy-test-'));
});

afterAll(async () => {
    await fs.promises.rm(tempDir, { recursive: true, force: true });
});

const createClient = (response: unknown, fetchFile = vi.fn(async () => undefined)) => {
    const invoke = vi.fn<ProxyInvoke>(async () => response);
    return { client: createLambdaProxyHttpClient({ invoke, fetchFile, region: 'ap-east-2' }), invoke, fetchFile };
};

const catchError = (promise: Promise<unknown>): Promise<unknown> => promise.then(() => undefined, (error: unknown) => error);

describe('createLambdaProxyHttpClient', () => {
    describe('postJson', () => {
        it('should send the JSON body through the proxy and parse the response', async () => {
            const { client, invoke } = createClient({ ok: true, status: 200, body: '{"JID":"A"}' });

            await expect(client.postJson(API_URL, { token: 't', j: 'A' }, { Accept: 'application/json' })).resolves.toEqual({
                status: 200,
                data: { JID: 'A' },
            });
            expect(invoke).toHaveBeenCalledWith({
                action: 'request',
                method: 'POST',
                url: API_URL,
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: '{"token":"t","j":"A"}',
            });
        });

        it('should return a non-JSON body as text, like the direct client', async () => {
            const { client } = createClient({ ok: true, status: 200, body: '驗證失敗' });

            await expect(client.postJson(API_URL, {})).resolves.toEqual({ status: 200, data: '驗證失敗' });
        });
    });

    describe('getJson', () => {
        it('should send a GET without a body', async () => {
            const { client, invoke } = createClient({ ok: true, status: 200, body: '[{"title":"202609"}]' });

            await expect(client.getJson(FILE_URL, { Authorization: 'Bearer x' })).resolves.toEqual({
                status: 200,
                data: [{ title: '202609' }],
            });
            expect(invoke).toHaveBeenCalledWith({
                action: 'request',
                method: 'GET',
                url: FILE_URL,
                headers: { Authorization: 'Bearer x' },
            });
        });

        it('should return non-2xx responses without throwing', async () => {
            const { client } = createClient({ ok: true, status: 503, body: 'busy' });

            await expect(client.getJson(FILE_URL)).resolves.toEqual({ status: 503, data: 'busy' });
        });

        it('should return an empty body as an empty string', async () => {
            const { client } = createClient({ ok: true, status: 204, body: '' });

            await expect(client.getJson(FILE_URL)).resolves.toEqual({ status: 204, data: '' });
        });
    });

    describe('proxy failures', () => {
        it('should turn upstream and storage failures into retryable network errors', async () => {
            for (const kind of ['upstream', 'storage']) {
                const { client } = createClient({ ok: false, error: { kind, code: 'TimeoutError' } });

                const error = await catchError(client.getJson(FILE_URL));

                expect(error).toBeInstanceOf(NetworkError);
                expect((error as NetworkError).code).toBe('TimeoutError');
                expect(isRetryableError(error)).toBe(true);
            }
        });

        it('should not retry a request the proxy refuses', async () => {
            for (const kind of ['rejected', 'too-large']) {
                const { client } = createClient({ ok: false, error: { kind, code: 'host-not-allowed' } });

                const error = await catchError(client.postJson('https://example.com/', {}));

                expect(error).toBeInstanceOf(ProxyRejectedError);
                expect((error as ProxyRejectedError).code).toBe('host-not-allowed');
                expect(isRetryableError(error)).toBe(false);
            }
        });

        it('should treat a malformed proxy response as a network error', async () => {
            const malformed = [
                null,
                'text',
                {},
                { ok: true },
                { ok: true, status: '200', body: '' },
                { ok: true, status: 200 },
                { ok: true, status: 200, body: 1 },
                { ok: false },
                { ok: false, error: { kind: 'upstream' } },
            ];
            for (const response of malformed) {
                const { client } = createClient(response);

                await expect(client.getJson(FILE_URL)).rejects.toThrow(NetworkError);
            }
        });

        it('should keep request headers and bodies out of error messages', async () => {
            const { client } = createClient({ ok: false, error: { kind: 'upstream', code: 'ConnectionResetError' } });

            const error = await catchError(
                client.postJson(API_URL, { password: 'secret-password' }, { Authorization: 'Bearer secret-token' })
            );

            expect(JSON.stringify(error)).not.toMatch(/secret/);
            expect(String((error as Error).stack)).not.toMatch(/secret/);
        });
    });

    describe('download', () => {
        const writeFile = (content: string) =>
            vi.fn(async (_url: string, destPath: string) => {
                await fs.promises.writeFile(destPath, content);
            });

        it('should ask the proxy to store the file and then fetch it from the returned URL', async () => {
            const dest = path.join(tempDir, 'ok.rar');
            const fetchFile = writeFile('RAR-bytes');
            const { client, invoke } = createClient({ ok: true, status: 200, downloadUrl: PRESIGNED_URL, bytes: 9 }, fetchFile);

            await client.download(FILE_URL, dest, { Authorization: 'Bearer x' });

            expect(invoke).toHaveBeenCalledWith({ action: 'download', url: FILE_URL, headers: { Authorization: 'Bearer x' } });
            expect(fetchFile).toHaveBeenCalledWith(PRESIGNED_URL, dest);
            expect(await fs.promises.readFile(dest, 'utf8')).toBe('RAR-bytes');
        });

        it('should throw HttpStatusError with the judicial URL when the upstream download fails', async () => {
            const { client, fetchFile } = createClient({ ok: true, status: 401 });

            const error = await catchError(client.download(FILE_URL, path.join(tempDir, 'x')));

            expect(error).toBeInstanceOf(HttpStatusError);
            expect((error as HttpStatusError).status).toBe(401);
            expect((error as Error).message).toContain(FILE_URL);
            expect(fetchFile).not.toHaveBeenCalled();
        });

        it('should fail when the proxy reports success without a download URL', async () => {
            for (const response of [
                { ok: true, status: 200 },
                { ok: true, status: 200, downloadUrl: PRESIGNED_URL },
                { ok: true, status: 200, downloadUrl: 1, bytes: 9 },
            ]) {
                const { client } = createClient(response);

                await expect(client.download(FILE_URL, path.join(tempDir, 'x'))).rejects.toThrow(NetworkError);
            }
        });

        it('should only fetch the stored file from S3 in the proxy region over https', async () => {
            const untrusted = [
                'http://bucket.s3.ap-east-2.amazonaws.com/downloads/key',
                'https://169.254.169.254/latest/meta-data/',
                'https://example.com/downloads/key',
                'https://bucket.s3.ap-east-2.amazonaws.com.evil.example/downloads/key',
                'https://evil.example/?x=.s3.ap-east-2.amazonaws.com/downloads/',
                'https://bucket.s3.us-east-1.amazonaws.com/downloads/key',
                'https://user:pw@bucket.s3.ap-east-2.amazonaws.com/downloads/key',
                'https://bucket.s3.ap-east-2.amazonaws.com:8443/downloads/key',
                'https://bucket.s3.ap-east-2.amazonaws.com/other/key',
                'not a url',
            ];
            for (const downloadUrl of untrusted) {
                const { client, fetchFile } = createClient({ ok: true, status: 200, downloadUrl, bytes: 9 });

                await expect(client.download(FILE_URL, path.join(tempDir, 'x'))).rejects.toThrow(NetworkError);
                expect(fetchFile).not.toHaveBeenCalled();
            }
        });

        it('should fail when the fetched file is shorter than the proxy stored', async () => {
            const dest = path.join(tempDir, 'short.rar');
            const { client } = createClient({ ok: true, status: 200, downloadUrl: PRESIGNED_URL, bytes: 100 }, writeFile('RAR'));

            const error = await catchError(client.download(FILE_URL, dest));

            expect(error).toBeInstanceOf(NetworkError);
            expect(isRetryableError(error)).toBe(true);
        });

        it('should not leak the presigned URL when fetching the stored file fails', async () => {
            const fetchFile = vi.fn(async () => {
                throw new HttpStatusError(403, PRESIGNED_URL);
            });
            const { client } = createClient({ ok: true, status: 200, downloadUrl: PRESIGNED_URL, bytes: 9 }, fetchFile);

            const error = await catchError(client.download(FILE_URL, path.join(tempDir, 'x')));

            expect(error).toBeInstanceOf(NetworkError);
            expect(isRetryableError(error)).toBe(true);
            expect(JSON.stringify(error)).not.toMatch(/presigned-secret|X-Amz/);
            expect(String((error as Error).stack)).not.toMatch(/presigned-secret|X-Amz/);
        });

        it('should pass through network errors from fetching the stored file', async () => {
            const failure = new NetworkError('連線失敗：ECONNRESET', 'ECONNRESET');
            const fetchFile = vi.fn(async () => {
                throw failure;
            });
            const { client } = createClient({ ok: true, status: 200, downloadUrl: PRESIGNED_URL, bytes: 9 }, fetchFile);

            await expect(client.download(FILE_URL, path.join(tempDir, 'x'))).rejects.toBe(failure);
        });
    });
});
