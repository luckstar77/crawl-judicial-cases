// 以 AWS SDK 同步呼叫轉送函式。憑證走 SDK 預設來源（EC2 的執行個體角色），程式與 .env 都不放金鑰。
import { InvokeCommand, LambdaClient } from '@aws-sdk/client-lambda';
import { NetworkError } from './http';
import { ProxyInvoke } from './http-lambda-proxy';

export interface LambdaInvokeOutput {
    FunctionError?: string;
    Payload?: Uint8Array;
}

export interface LambdaSender {
    send(command: InvokeCommand): Promise<LambdaInvokeOutput>;
}

/** 轉送函式的逾時是 300 秒（每月 RAR 要先存到 S3），用戶端要等得比它久 */
const INVOKE_TIMEOUT_MS = 320_000;
const CONNECT_TIMEOUT_MS = 10_000;
const UNKNOWN_ERROR_NAME = 'UnknownError';

/** 重試交給呼叫端的 withRetry：SDK 再重試一層，一次逾時會變成好幾次 300 秒的呼叫 */
const SDK_MAX_ATTEMPTS = 1;

export const createLambdaClient = (region: string): LambdaClient =>
    new LambdaClient({
        region,
        maxAttempts: SDK_MAX_ATTEMPTS,
        requestHandler: { requestTimeout: INVOKE_TIMEOUT_MS, connectionTimeout: CONNECT_TIMEOUT_MS },
    });

const errorName = (error: unknown): string => (error instanceof Error && error.name ? error.name : UNKNOWN_ERROR_NAME);

export const createLambdaInvoke = (sender: LambdaSender, functionName: string): ProxyInvoke => async (request) => {
    let output: LambdaInvokeOutput;
    try {
        output = await sender.send(
            new InvokeCommand({ FunctionName: functionName, Payload: Buffer.from(JSON.stringify(request), 'utf8') })
        );
    } catch (error) {
        // SDK 的錯誤物件可能帶有請求內容（Token、帳密），只保留錯誤名稱
        const name = errorName(error);
        throw new NetworkError(`無法呼叫轉送函式：${name}`, name);
    }
    if (output.FunctionError) {
        // 逾時、回應超過 6 MB 或函式本身的錯誤；細節在 CloudWatch Logs，這裡不轉述回應內容
        throw new NetworkError(`轉送函式執行失敗（${output.FunctionError}）`);
    }
    try {
        return JSON.parse(Buffer.from(output.Payload ?? []).toString('utf8'));
    } catch {
        throw new NetworkError('轉送函式的回應不是 JSON');
    }
};
