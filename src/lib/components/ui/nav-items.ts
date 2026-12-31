export type Tab = 'add' | 'ai-entry' | 'summary' | 'setting';
type NavPath = '/' | '/ai-entry' | '/summary' | '/setting';

export const items: { key: Tab; label: string; path: NavPath; icon: string }[] = [
	{ key: 'add', label: '新增', path: '/', icon: 'ph:file-plus-duotone' },
	{
		key: 'ai-entry',
		label: 'AI 記帳',
		path: '/ai-entry',
		icon: 'ph:sparkle-duotone'
	},
	{ key: 'summary', label: '統計', path: '/summary', icon: 'ph:chart-line-up-duotone' },
	{
		key: 'setting',
		label: '更多功能',
		path: '/setting',
		icon: 'ph:stack-simple-duotone'
	}
];

export function matchNavTab(
	routeId: string | null
): { tab: Tab; current: 'page' | 'true' } | undefined {
	const item = items.find((item) => item.path === routeId);
	if (item) {
		return { tab: item.key, current: 'page' };
	}

	switch (routeId) {
		case '/settle':
		case '/search':
		case '/drafts':
		case '/scheduled':
			return { tab: 'setting', current: 'true' };
		default:
			return undefined;
	}
}
