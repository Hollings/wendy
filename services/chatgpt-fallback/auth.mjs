import { mkdir, readFile, rename, rmdir, writeFile } from 'node:fs/promises';
import { dirname } from 'node:path';
import { randomUUID } from 'node:crypto';
export const RESOURCE = 'https://api.openai.com/v1';
export const TOKEN_URL = 'https://auth.openai.com/api/accounts/oauth/token';
export async function saveAccount(path, account) {
    await mkdir(dirname(path), { recursive: true, mode: 0o700 });
    const temp = path + '.' + randomUUID() + '.tmp';
    await writeFile(temp, JSON.stringify(account), { mode: 0o600 });
    await rename(temp, path);
}
export async function readAccount(path) {
    const account = JSON.parse(await readFile(path, 'utf8'));
    if (!account.client_id || account.client_id === 'dynamic_agent_client' || !account.access_token ||
        !account.refresh_token || !Number.isFinite(account.expires_at) ||
        !Array.isArray(account.scopes) || !account.scopes.includes('chatgpt.tokens.use.direct'))
        throw new Error('ChatGPT plan access is not enabled. Run npm run login in services/connectome.');
    return account;
}
// All per-channel workers share one rotating token set; serialize renewals.
export function credentialResolver(path, fetcher = fetch) {
    let lastToken = '';
    return async ({ forceRefresh, signal }) => {
        let account = await readAccount(path);
        const originalToken = account.access_token;
        if ((!forceRefresh || (lastToken && account.access_token !== lastToken)) &&
            account.expires_at > Date.now() + 60000) {
            lastToken = account.access_token;
            return { token: lastToken };
        }
        const lock = path + '.refresh-lock';
        let acquired = false;
        const deadline = Date.now() + 35000;
        while (!acquired && Date.now() < deadline) {
            signal?.throwIfAborted();
            try {
                await mkdir(lock);
                acquired = true;
            }
            catch (err) {
                if (err.code !== 'EEXIST')
                    throw err;
                await new Promise(resolve => setTimeout(resolve, 100));
                account = await readAccount(path);
                if (account.access_token !== originalToken && account.expires_at > Date.now() + 60000) {
                    lastToken = account.access_token;
                    return { token: lastToken };
                }
            }
        }
        if (!acquired)
            throw new Error('ChatGPT token refresh is busy; restart the host or remove a stale refresh lock while it is stopped');
        try {
            const current = await readAccount(path);
            if (current.access_token !== originalToken && current.expires_at > Date.now() + 60000) {
                lastToken = current.access_token;
                return { token: lastToken };
            }
            const response = await fetcher(TOKEN_URL, {
                method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded' },
                signal: AbortSignal.any([signal ?? new AbortController().signal, AbortSignal.timeout(30000)]),
                body: new URLSearchParams({ grant_type: 'refresh_token', client_id: current.client_id,
                    refresh_token: current.refresh_token, resource: RESOURCE }),
            });
            if (!response.ok) {
                if (response.status === 429 || response.status >= 500)
                    throw new Error(`ChatGPT refresh service unavailable (HTTP ${response.status}); retry shortly`);
                throw new Error(`ChatGPT sign-in expired or refresh failed (HTTP ${response.status}); run npm run login again`);
            }
            const body = await response.json();
            if (!body.access_token || !body.refresh_token || !Number.isFinite(body.expires_in) || body.expires_in <= 0 ||
                !body.scope?.split(' ').includes('chatgpt.tokens.use.direct'))
                throw new Error('The refreshed session did not grant ChatGPT plan access');
            account = { ...current, access_token: body.access_token, refresh_token: body.refresh_token,
                id_token: body.id_token ?? current.id_token, scopes: body.scope.split(' '),
                expires_at: Date.now() + body.expires_in * 1000, earliest_refresh_at: body.earliest_refresh_at };
            await saveAccount(path, account);
            lastToken = account.access_token;
            return { token: lastToken };
        }
        finally {
            await rmdir(lock);
        }
    };
}
