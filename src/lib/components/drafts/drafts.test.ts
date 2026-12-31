import { expect, it } from 'vitest';
import { source, midnight, taiwanDay, editPayload, equalShares } from './drafts';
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
	shares_json: equalShares(5, ['a', 'b'])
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
