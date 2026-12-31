import { accountIdentity } from '$lib/stores/session.store';
import { readFileSync } from 'node:fs';
import { expect, it, vi } from 'vitest';
import {
	liveTargets,
	scheduleHighlight,
	source,
	midnight,
	taiwanDay,
	editPayload,
	equalShares
} from './drafts';
it('shows only the mapped creator and generic MCP attribution', () => {
	const row = {
		created_by_email: 'a',
		source_client_id: 'Claude ChatGPT',
		created_at: '2025-01-01T16:10:00Z'
	};
	for (const compact of [true, false]) {
		const label = source(row, { a: { name: '小明' } }, compact);
		expect(label).toContain(compact ? 'MCP · 小明' : '小明 · MCP agent 提出');
		expect(label).not.toMatch(/Claude|ChatGPT/);
	}
	expect(source(row, {})).toContain('來源：a ·');
});
it('round trips Taipei midnight across a UTC month boundary', () => {
	expect(midnight('2025-02-01')).toBe('2025-02-01T00:00:00+08:00');
	expect(taiwanDay('2025-01-31T16:00:00Z')).toBe('2025-02-01');
});
it.each(['2025-02-29', '9999-01-01', 'invalid'])('rejects invalid or future day %s', (day) =>
	expect(() => midnight(day)).toThrow()
);
const input = {
	scope: 'household' as const,
	amount: 5,
	day: '2025-01-01',
	note: ' 茶 ',
	category_id: 'c',
	payer_email: 'b',
	shares_json: equalShares(5, ['a', 'b'], ['a', 'b'])
};
const build = (changes: Partial<Parameters<typeof editPayload>[0]>) =>
	editPayload({ ...input, ...changes }, 'a', ['a', 'b'], ['c']);
it('preserves integer totals and locks personal splits', () => {
	expect(build({})).toMatchObject({ note: '茶', currency: 'TWD', shares_json: { a: 3, b: 2 } });
	expect(build({ scope: 'personal' })).toMatchObject({ payer_email: 'a', shares_json: { a: 5 } });
});
it.each<Parameters<typeof build>[0]>([
	{ note: ' ' },
	{ amount: 0 },
	{ amount: 1.5 },
	{ category_id: 'x' },
	{ payer_email: 'x' },
	{ shares_json: { a: 5 } },
	{ shares_json: { a: 1, b: 2 } },
	{ shares_json: { a: 6, b: -1 } },
	{ shares_json: { a: 1, x: 4 } }
])('rejects invalid edits %j', (changes) => expect(() => build(changes)).toThrow());
it('splits only among selected current household members', () => {
	expect(equalShares(5, ['a', 'removed', 'b'], ['a', 'b', 'c'])).toEqual({ a: 3, b: 2 });
});
it('reconciles selected IDs against pending and unexpired rows down to zero', () => {
	const selected = ['a', 'b', 'c'];
	expect(
		liveTargets(
			[
				{ id: 'a', expires_at: '2099-01-01' },
				{ id: 'b', expires_at: '2000-01-01' }
			],
			selected
		)
	).toEqual(['a']);
	expect(liveTargets([], selected)).toEqual([]);
});
it('cancels navigation frames and scrolls once per handled highlight', () => {
	const scroll = vi.fn();
	const handled = new Set<string>();
	const frames = new Map<number, () => void>();
	vi.stubGlobal('requestAnimationFrame', (fn: () => void) => {
		frames.set(1, fn);
		return 1;
	});
	vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
	try {
		scheduleHighlight('a', handled, scroll)?.();
		expect(frames.size).toBe(0);
		scheduleHighlight('a', handled, scroll);
		frames.get(1)?.();
		frames.clear();
		scheduleHighlight('a', handled, scroll);
		expect(frames.size).toBe(0);
		expect(scroll).toHaveBeenCalledTimes(1);
	} finally {
		vi.unstubAllGlobals();
	}
});
const inbox = readFileSync('src/routes/drafts/+page.svelte', 'utf8');
const theme = readFileSync('src/lib/theme.css', 'utf8');
it('uses a shadow-independent highlight and theme tokens for draft warnings and statuses', () => {
	const bell = readFileSync('src/lib/components/drafts/DraftNotificationBell.svelte', 'utf8');
	expect(inbox).toContain('class:draft-highlight');
	expect(theme).toMatch(/\.draft-highlight\s*\{[^}]*outline: 2px solid var\(--c-text\)/);
	for (const component of [inbox, bell]) {
		expect(component).toContain('draft-badge');
		expect(component).not.toMatch(/text-(amber|green)-700/);
	}
	expect(theme).toMatch(
		/\.draft-badge\s*\{[^}]*color: var\(--c-text\)[^}]*background: var\(--muted\)/
	);
});
it('reserves intrinsic width for the owner-selected middle action', () => {
	expect(inbox).toMatch(/grid-cols-\[1fr_auto_1fr\][^]*?>通過<[^]*?>修改後通過<[^]*?>拒絕</);
});

it('distinguishes replacement accounts with the same email and falls back when IDs are absent', () => {
	expect(accountIdentity({ id: 'a', email: 'same' })).not.toBe(
		accountIdentity({ id: 'b', email: 'same' })
	);
	expect(accountIdentity({ email: 'same' })).toBe('same');
	expect(accountIdentity(null)).toBeNull();
});
