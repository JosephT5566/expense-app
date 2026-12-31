import { isConsentRoute, listenForExpenses } from './route';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { loginRedirect, signIn } from '$lib/supabase/auth';
import {
	authorizationId,
	clientInfo,
	loadConsent,
	permissions,
	safeRedirect,
	submitConsent
} from './consent';

const mocks = vi.hoisted(() => ({
	oauth: {
		getAuthorizationDetails: vi.fn(),
		approveAuthorization: vi.fn(),
		denyAuthorization: vi.fn()
	},
	settings: vi.fn(),
	login: vi.fn()
}));
vi.mock('$lib/supabase/supabaseClient', () => ({
	supabase: { auth: { oauth: mocks.oauth, signInWithOAuth: mocks.login } }
}));
vi.mock('$lib/data/appSetting.fetcher', () => ({ listAppSetting: mocks.settings }));
vi.mock('$app/paths', () => ({ base: '/expense-app' }));
vi.mock('$app/state', () => ({ page: { url: new URL('https://app.test/expense-app/') } }));

const origin = 'https://app.test';
const path = '/oauth/consent?authorization_id=abc';
const user = { id: 'u', email: 'm@example.test' };
const client = {
	id: 'app',
	name: '<script>',
	uri: 'https://app.test/path',
	logo_uri: 'https://app.test/logo'
};
const redirect_url = 'https://client.test/callback?code=abc';
const details = {
	client,
	user,
	authorization_id: 'abc',
	scope: 'openid email',
	redirect_uri: redirect_url
};
beforeEach(() => {
	vi.resetAllMocks();
	mocks.settings.mockResolvedValue([{ allowed_emails: [user.email] }]);
});
describe('Google login', () => {
	it.each(['', '/expense-app'])('preserves base %s', (base) => {
		expect(loginRedirect(origin, base)).toBe(origin + base + '/');
		expect(loginRedirect(origin, base, path)).toBe(origin + base + path);
		expect(loginRedirect(origin, base, base + path)).toBe(origin + base + path);
	});
	it.each([
		'https://evil.com',
		'//evil.com',
		'javascript:alert(1)',
		'/\\evil.com',
		'/../outside',
		'/%2e%2e/outside',
		'/\n/evil.com'
	])('rejects %s', (value) => {
		expect(loginRedirect(origin, '/expense-app', value)).toBe(origin + '/expense-app/');
	});
	it('passes the safe return URL to Supabase', async () => {
		await signIn(path);
		expect(mocks.login).toHaveBeenCalledWith({
			provider: 'google',
			options: {
				redirectTo: origin + '/expense-app' + path,
				queryParams: { prompt: 'select_account' }
			}
		});
	});
});
it('requires one path-safe authorization id', () => {
	expect(authorizationId(new URL(origin + path))).toBe('abc');
	for (const query of [
		'',
		'?authorization_id=',
		'?authorization_id=../x',
		'?authorization_id=a&authorization_id=b'
	]) {
		expect(authorizationId(new URL(origin + '/' + query))).toBeNull();
	}
});
it.each(['', 'openid profile email', 'expenses:read', 'phone'])(
	'maps %s to queries and reviewed drafts',
	(scope) => {
		expect(permissions(scope)).toEqual([
			expect.objectContaining({
				title: '唯讀查詢記帳紀錄',
				tag: '唯讀',
				description: expect.not.stringContaining('僅提供唯讀')
			}),
			expect.objectContaining({
				title: '建立草稿支出（需家庭成員審核後才入帳）',
				tag: '草稿'
			})
		]);
	}
);
it('keeps names as text and extracts hostnames', () => {
	expect(clientInfo(client, redirect_url)).toEqual({
		name: '<script>',
		website: 'app.test',
		destination: 'client.test',
		logo: client.logo_uri
	});
	expect(clientInfo({ id: 'app' }, 'invalid').name).toBe('app');
});
it.each([
	'http://example.test',
	'javascript:alert(1)',
	'data:text/html,hello',
	'//example.test',
	'bad'
])('rejects logo %s', (logo_uri) => {
	expect(clientInfo({ ...client, logo_uri }, redirect_url).logo).toBeNull();
});
it.each(['javascript:alert(1)', 'data:text/html,hello', '//evil.test', '/relative'])(
	'rejects redirect %s',
	(value) => expect(() => safeRedirect(value)).toThrow()
);
it('allows loopback HTTP', () =>
	expect(safeRedirect('http://localhost/cb')).toBe('http://localhost/cb'));
it('loads matching details', async () => {
	mocks.oauth.getAuthorizationDetails.mockResolvedValue({ data: details });
	expect(await loadConsent('abc', user)).toMatchObject({
		kind: 'ready',
		client: { name: client.name }
	});
	expect(mocks.oauth.getAuthorizationDetails).toHaveBeenCalledWith('abc');
});
it('handles prior consent', async () => {
	mocks.oauth.getAuthorizationDetails.mockResolvedValue({ data: { redirect_url } });
	expect(await loadConsent('abc', user)).toEqual({ kind: 'redirect', url: redirect_url });
});
it('blocks non-members before even checking prior consent', async () => {
	mocks.settings.mockResolvedValue([]);
	expect(await loadConsent('abc', user)).toEqual({ kind: 'blocked' });
	expect(mocks.oauth.getAuthorizationDetails).not.toHaveBeenCalled();
});
it.each([
	{ error: new Error('expired') },
	{ data: { ...details, user: { id: 'other' } } },
	{ data: { redirect_url: 'javascript:alert(1)' } }
])('fails closed on invalid details', async (response) => {
	mocks.oauth.getAuthorizationDetails.mockResolvedValue(response);
	await expect(loadConsent('abc', user)).rejects.toThrow();
});
it.each([true, false])('validates the decision redirect (approve=%s)', async (approve) => {
	const action = approve ? mocks.oauth.approveAuthorization : mocks.oauth.denyAuthorization;
	action
		.mockResolvedValueOnce({ data: { redirect_url } })
		.mockResolvedValueOnce({ error: new Error('failed') })
		.mockResolvedValueOnce({ data: { redirect_url: 'javascript:alert(1)' } });
	expect(await submitConsent('abc', approve, details.redirect_uri)).toBe(redirect_url);
	expect(action).toHaveBeenCalledWith('abc', { skipBrowserRedirect: true });
	await expect(submitConsent('abc', approve, details.redirect_uri)).rejects.toThrow('failed');
	await expect(submitConsent('abc', approve, details.redirect_uri)).rejects.toThrow();
});
it.each([
	'http://remote.test/cb',
	'https://user:pass@client.test/callback',
	'http://localhost.example/cb'
])('blocks %s', (value) => expect(() => safeRedirect(value)).toThrow());
it.each(['localhost', '127.0.0.1', '[::1]'])('allows loopback %s', (host) => {
	const url = 'http://' + host + ':3000/cb';
	expect(safeRedirect(url)).toBe(url);
});
it.each([true, false])('binds the decision to the callback (approve=%s)', async (approve) => {
	const action = approve ? mocks.oauth.approveAuthorization : mocks.oauth.denyAuthorization;
	for (const url of [
		'https://other.test/callback',
		'https://client.test/other',
		'https://client.test:8443/callback'
	]) {
		action.mockResolvedValueOnce({ data: { redirect_url: url } });
		await expect(submitConsent('abc', approve, details.redirect_uri)).rejects.toThrow();
	}
	expect(safeRedirect(redirect_url, 'https://client.test/callback')).toBe(redirect_url);
});
it.each(['', '/expense-app'])('isolates consent on sign-out under %s', (base) => {
	const url = new URL(origin + base + path);
	const start = vi.fn(() => {
		url.href = origin + base + '/';
		return vi.fn();
	});
	listenForExpenses(isConsentRoute(url.pathname.slice(base.length)), start);
	expect(start).not.toHaveBeenCalled();
	expect(authorizationId(url)).toBe('abc');
	listenForExpenses(isConsentRoute('/'), start);
	expect(start).toHaveBeenCalledOnce();
});
