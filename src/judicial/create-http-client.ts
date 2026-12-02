// 依環境變數決定同步工作怎麼連司法院：直接連線（主機在台灣），或經由 AWS 台北的轉送函式（主機不在台灣）。
import { createAxiosHttpClient, HttpClient } from './http';
import { createLambdaProxyHttpClient } from './http-lambda-proxy';
import { createLambdaClient, createLambdaInvoke } from './lambda-invoke';

const DEFAULT_PROXY_REGION = 'ap-east-2';

export interface ProxyTarget {
    functionName: string;
    region: string;
}

/** 設定了 JUDICIAL_PROXY_FUNCTION 才經由轉送函式；JUDICIAL_PROXY_REGION 預設是台北 */
export const resolveProxyTarget = (env: NodeJS.ProcessEnv): ProxyTarget | undefined => {
    const functionName = env.JUDICIAL_PROXY_FUNCTION;
    if (!functionName) {
        return undefined;
    }
    return { functionName, region: env.JUDICIAL_PROXY_REGION || DEFAULT_PROXY_REGION };
};

export const createHttpClient = (env: NodeJS.ProcessEnv = process.env): HttpClient => {
    const target = resolveProxyTarget(env);
    if (!target) {
        return createAxiosHttpClient();
    }
    // S3 的短效網址不會轉址；不跟隨轉址，連線對象就只會是驗證過的那個網址
    const storedFiles = createAxiosHttpClient({ maxRedirects: 0 });
    return createLambdaProxyHttpClient({
        invoke: createLambdaInvoke(createLambdaClient(target.region), target.functionName),
        fetchFile: (url, destPath) => storedFiles.download(url, destPath),
        region: target.region,
    });
};
