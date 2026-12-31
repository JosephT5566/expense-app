import { supabase } from '$lib/supabase/supabaseClient';
import { listAppSetting } from '$lib/data/appSetting.fetcher';
import type { AppUser } from '$lib/types/user';

export function authorizationId(url: URL) {
	const ids = url.searchParams.getAll('authorization_id');
	return ids.length === 1 && /^[\w-]+$/.test(ids[0]) ? ids[0] : null;
}

function webUrl(value?: string | null) {
	if (!value) {
		return null;
	}
	try {
		const url = new URL(value);
		return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password
			? url
			: null;
	} catch {
		return null;
	}
}

export function clientInfo(
	client: { name?: string | null; id: string; uri?: string | null; logo_uri?: string | null },
	redirect: string
) {
	const logo = webUrl(client.logo_uri);
	return {
		name: client.name?.trim() || client.id || '應用程式',
		logo: logo?.protocol === 'https:' ? logo.href : null,
		website: webUrl(client.uri)?.hostname,
		destination: webUrl(redirect)?.hostname
	};
}

export function permissions(scope: string) {
	// Supabase's standard identity scopes all grant the same MCP permissions.
	const scopes = new Set(scope.split(/\s+/).filter(Boolean));
	const rules: {
		requiredScope?: string;
		item: { title: string; tag: string; description: string };
	}[] = [
		{
			item: {
				title: '唯讀查詢記帳紀錄',
				tag: '唯讀',
				description: '透過 JoPie MCP 唯讀查詢你和家庭的支出、分類統計與結算狀態。'
			}
		},
		{
			item: {
				title: '建立草稿支出（需家庭成員審核後才入帳）',
				tag: '草稿',
				description: '應用程式可以提出支出草稿，經家庭成員審核通過後才會記入帳本。'
			}
		}
	];
	return rules
		.filter((rule) => !rule.requiredScope || scopes.has(rule.requiredScope))
		.map((rule) => rule.item);
}

export function safeRedirect(value: string, expected?: string) {
	const url = webUrl(value);
	if (
		!url ||
		(url.protocol === 'http:' && !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname))
	) {
		throw new Error('Invalid OAuth redirect');
	}
	if (expected !== undefined) {
		const target = webUrl(expected);
		if (!target || target.origin !== url.origin || target.pathname !== url.pathname) {
			throw new Error('OAuth redirect mismatch');
		}
	}
	return url.href;
}

export async function loadConsent(id: string, user: AppUser) {
	const settings = await listAppSetting();
	const allowed = settings[0]?.allowed_emails;
	if (!user.email || !Array.isArray(allowed) || !allowed.includes(user.email)) {
		return { kind: 'blocked' } as const;
	}
	const { data, error } = await supabase.auth.oauth.getAuthorizationDetails(id);
	if (error) {
		throw error;
	}
	if ('redirect_url' in data) {
		return { kind: 'redirect', url: safeRedirect(data.redirect_url) } as const;
	}
	if (data.authorization_id !== id || data.user.id !== user.id) {
		throw new Error('Authorization mismatch');
	}
	return {
		kind: 'ready',
		redirectUri: safeRedirect(data.redirect_uri),
		client: clientInfo(data.client, data.redirect_uri),
		permissions: permissions(data.scope)
	} as const;
}

export async function submitConsent(id: string, approve: boolean, redirectUri: string) {
	const oauth = supabase.auth.oauth;
	const options = { skipBrowserRedirect: true };
	const { data, error } = approve
		? await oauth.approveAuthorization(id, options)
		: await oauth.denyAuthorization(id, options);
	if (error) {
		throw error;
	}
	return safeRedirect(data.redirect_url, redirectUri);
}
