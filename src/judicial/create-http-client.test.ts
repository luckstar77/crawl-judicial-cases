import { describe, expect, it } from 'vitest';
import { createHttpClient, resolveProxyTarget } from './create-http-client';

describe('resolveProxyTarget', () => {
    it('should connect directly when no proxy function is configured', () => {
        expect(resolveProxyTarget({})).toBeUndefined();
        expect(resolveProxyTarget({ JUDICIAL_PROXY_FUNCTION: '' })).toBeUndefined();
        expect(resolveProxyTarget({ JUDICIAL_PROXY_REGION: 'ap-east-2' })).toBeUndefined();
    });

    it('should default to the Taipei region', () => {
        expect(resolveProxyTarget({ JUDICIAL_PROXY_FUNCTION: 'judicial-proxy' })).toEqual({
            functionName: 'judicial-proxy',
            region: 'ap-east-2',
        });
    });

    it('should use the configured region', () => {
        expect(resolveProxyTarget({ JUDICIAL_PROXY_FUNCTION: 'judicial-proxy', JUDICIAL_PROXY_REGION: 'ap-east-1' })).toEqual({
            functionName: 'judicial-proxy',
            region: 'ap-east-1',
        });
    });
});

describe('createHttpClient', () => {
    it('should build a client for both the direct and the proxied mode', () => {
        for (const env of [{}, { JUDICIAL_PROXY_FUNCTION: 'judicial-proxy' }]) {
            const client = createHttpClient(env);

            expect(typeof client.postJson).toBe('function');
            expect(typeof client.getJson).toBe('function');
            expect(typeof client.download).toBe('function');
        }
    });
});
