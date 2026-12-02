// 經由 AWS 台北的轉送函式（proxy-lambda/）呼叫司法院 API。主機不在台灣時使用：司法院擋境外 IP。
// 請求與回應的格式見 proxy-lambda/lambda_function.py 開頭的說明。
import * as fs from 'fs';
import { HttpClient, HttpHeaders, HttpResponse, HttpStatusError, isSuccessStatus, NetworkError } from './http';

export type ProxyRequest =
    | { action: 'request'; method: 'GET' | 'POST'; url: string; headers: HttpHeaders; body?: string }
    | { action: 'download'; url: string; headers: HttpHeaders };

/** 把請求交給轉送函式，傳回它的回應（格式尚未驗證） */
export type ProxyInvoke = (request: ProxyRequest) => Promise<unknown>;

export interface LambdaProxyHttpClientOptions {
    invoke: ProxyInvoke;
    /** 以轉送函式回傳的短效網址下載暫存在 S3 的檔案 */
    fetchFile: (url: string, destPath: string) => Promise<void>;
    /** 轉送函式所在的 AWS 區域；暫存檔只從這個區域的 S3 下載 */
    region: string;
}

/** 轉送函式拒絕請求（網址不在允許清單、回應超過上限等）；重試也不會成功 */
export class ProxyRejectedError extends Error {
    constructor(public readonly code: string) {
        super(`轉送函式拒絕請求：${code}`);
        this.name = 'ProxyRejectedError';
    }
}

const NON_RETRYABLE_KINDS = ['rejected', 'too-large'];
const MALFORMED_RESPONSE = '轉送函式回應格式錯誤';
/** 與 proxy-lambda/lambda_function.py 的 DOWNLOAD_PREFIX 相同 */
const STORED_FILE_PATH_PREFIX = '/downloads/';

type ProxySuccess = Record<string, unknown> & { status: number };

const isRecord = (value: unknown): value is Record<string, unknown> =>
    typeof value === 'object' && value !== null && !Array.isArray(value);

const isProxySuccess = (response: Record<string, unknown>): response is ProxySuccess =>
    response.ok === true && typeof response.status === 'number';

/** 轉送成功就傳回回應；失敗時依種類丟出可重試的 NetworkError 或不可重試的 ProxyRejectedError */
const readSuccess = (response: unknown): ProxySuccess => {
    if (!isRecord(response)) {
        throw new NetworkError(MALFORMED_RESPONSE);
    }
    if (isProxySuccess(response)) {
        return response;
    }
    const { error } = response;
    if (response.ok !== false || !isRecord(error) || typeof error.kind !== 'string' || typeof error.code !== 'string') {
        throw new NetworkError(MALFORMED_RESPONSE);
    }
    if (NON_RETRYABLE_KINDS.includes(error.kind)) {
        throw new ProxyRejectedError(error.code);
    }
    throw new NetworkError(`轉送失敗（${error.kind}）：${error.code}`, error.code);
};

/**
 * 暫存檔的網址必須是 https、指向該區域的 S3、路徑在 downloads/ 底下。
 * 主機會直接連這個網址，不能因為轉送函式回傳了別的位址就去連內部服務。
 */
const isStoredFileUrl = (url: string, region: string): boolean => {
    try {
        const parsed = new URL(url);
        return (
            parsed.protocol === 'https:' &&
            parsed.hostname.endsWith(`.s3.${region}.amazonaws.com`) &&
            parsed.pathname.startsWith(STORED_FILE_PATH_PREFIX) &&
            parsed.port === '' &&
            parsed.username === '' &&
            parsed.password === ''
        );
    } catch {
        return false;
    }
};

/** 與直接連線時的 axios 一致：內容是 JSON 就解析，否則保留文字 */
const parseBody = (body: string): unknown => {
    try {
        return JSON.parse(body);
    } catch {
        return body;
    }
};

export const createLambdaProxyHttpClient = (options: LambdaProxyHttpClientOptions): HttpClient => {
    const send = async (request: ProxyRequest): Promise<HttpResponse> => {
        const response = readSuccess(await options.invoke(request));
        if (typeof response.body !== 'string') {
            throw new NetworkError(MALFORMED_RESPONSE);
        }
        return { status: response.status, data: parseBody(response.body) };
    };

    return {
        postJson: (url, body, headers = {}) =>
            send({
                action: 'request',
                method: 'POST',
                url,
                headers: { 'Content-Type': 'application/json', ...headers },
                body: JSON.stringify(body),
            }),
        getJson: (url, headers = {}) => send({ action: 'request', method: 'GET', url, headers }),
        download: async (url, destPath, headers = {}) => {
            const response = readSuccess(await options.invoke({ action: 'download', url, headers }));
            if (!isSuccessStatus(response.status)) {
                throw new HttpStatusError(response.status, url);
            }
            const { downloadUrl, bytes } = response;
            if (typeof downloadUrl !== 'string' || typeof bytes !== 'number' || !isStoredFileUrl(downloadUrl, options.region)) {
                throw new NetworkError(MALFORMED_RESPONSE);
            }
            try {
                await options.fetchFile(downloadUrl, destPath);
            } catch (error) {
                // HttpStatusError 的訊息帶網址，而這個短效網址本身就是下載憑證，不可寫進日誌
                if (error instanceof HttpStatusError) {
                    throw new NetworkError(`暫存檔下載失敗：HTTP ${error.status}`);
                }
                throw error;
            }
            const { size } = await fs.promises.stat(destPath);
            if (size !== bytes) {
                throw new NetworkError(`暫存檔下載不完整：${size}/${bytes} 位元組`);
            }
        },
    };
};
