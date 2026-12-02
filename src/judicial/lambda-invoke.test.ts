import { InvokeCommand } from '@aws-sdk/client-lambda';
import { describe, expect, it, vi } from 'vitest';
import { isRetryableError, NetworkError } from './http';
import { createLambdaClient, createLambdaInvoke, LambdaSender } from './lambda-invoke';

const encode = (value: unknown): Uint8Array => Buffer.from(JSON.stringify(value), 'utf8');

const createSender = (output: Awaited<ReturnType<LambdaSender['send']>>) => {
    const send = vi.fn<LambdaSender['send']>(async () => output);
    return { sender: { send }, send };
};

const REQUEST = { action: 'request', method: 'GET', url: 'https://data.judicial.gov.tw/jdg/api/JList', headers: {} } as const;

const catchError = (promise: Promise<unknown>): Promise<unknown> => promise.then(() => undefined, (error: unknown) => error);

describe('createLambdaClient', () => {
    it('should target the given region and leave retries to the caller', async () => {
        const client = createLambdaClient('ap-east-2');

        await expect(client.config.region()).resolves.toBe('ap-east-2');
        await expect(client.config.maxAttempts()).resolves.toBe(1);
    });
});

describe('createLambdaInvoke', () => {
    it('should invoke the function with the request as JSON and return the decoded payload', async () => {
        const { sender, send } = createSender({ Payload: encode({ ok: true, status: 200, body: '查無資料' }) });

        const result = await createLambdaInvoke(sender, 'judicial-proxy')(REQUEST);

        expect(result).toEqual({ ok: true, status: 200, body: '查無資料' });
        const command = send.mock.calls[0][0];
        expect(command).toBeInstanceOf(InvokeCommand);
        expect(command.input.FunctionName).toBe('judicial-proxy');
        expect(JSON.parse(Buffer.from(command.input.Payload as Uint8Array).toString('utf8'))).toEqual(REQUEST);
    });

    it('should report a function error as a retryable network error', async () => {
        const { sender } = createSender({ FunctionError: 'Unhandled', Payload: encode({ errorMessage: 'secret-detail' }) });

        const error = await catchError(createLambdaInvoke(sender, 'judicial-proxy')(REQUEST));

        expect(error).toBeInstanceOf(NetworkError);
        expect(isRetryableError(error)).toBe(true);
        expect(JSON.stringify(error)).not.toMatch(/secret/);
        expect(String((error as Error).stack)).not.toMatch(/secret/);
    });

    it('should wrap SDK failures with the error name only', async () => {
        const sdkError = Object.assign(new Error('not authorized: Bearer secret-token'), { name: 'AccessDeniedException' });
        const sender: LambdaSender = { send: vi.fn(async () => Promise.reject(sdkError)) };

        const error = await catchError(
            createLambdaInvoke(sender, 'judicial-proxy')({ ...REQUEST, headers: { Authorization: 'Bearer secret-token' } })
        );

        expect(error).toBeInstanceOf(NetworkError);
        expect((error as NetworkError).code).toBe('AccessDeniedException');
        expect(JSON.stringify(error)).not.toMatch(/secret/);
        expect(String((error as Error).stack)).not.toMatch(/secret/);
    });

    it('should name a non-Error rejection generically', async () => {
        const sender: LambdaSender = { send: vi.fn(async () => Promise.reject('boom')) };

        const error = await catchError(createLambdaInvoke(sender, 'judicial-proxy')(REQUEST));

        expect(error).toBeInstanceOf(NetworkError);
        expect((error as NetworkError).code).toBe('UnknownError');
    });

    it('should reject an empty or non-JSON payload', async () => {
        for (const output of [{}, { Payload: Buffer.from('not json') }]) {
            const { sender } = createSender(output);

            await expect(createLambdaInvoke(sender, 'judicial-proxy')(REQUEST)).rejects.toThrow(NetworkError);
        }
    });
});
