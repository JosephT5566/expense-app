import { expect, it, vi, afterEach } from 'vitest';
import type { Draft } from '@jopie/semantic-entry-contract';
import { fromServerDrafts, draftChanges, effectiveDrafts } from './drafts';
import { sendFeedback } from '$lib/data/semantic-entry.fetcher';

vi.mock('$env/dynamic/public', () => ({
	env: { PUBLIC_SEMANTIC_ENTRY_URL: 'https://semantic.example.test' }
}));
vi.mock('$lib/supabase/supabaseClient', () => ({
	supabase: {
		auth: { getSession: async () => ({ data: { session: { access_token: 'synthetic' } } }) }
	}
}));
afterEach(() => {
	vi.unstubAllGlobals();
});
function sample(note: string): Draft {
	const field = <T>(value: T) => ({
		value,
		state: 'recognized' as const,
		source: 'image' as const,
		confidence: null
	});
	return {
		draftId: crypto.randomUUID(),
		note: field(note),
		amount: field(50),
		date: { ...field('2026-10-01'), defaulted: null },
		categoryId: field(null),
		currency: field('TWD'),
		scope: field('household'),
		payerEmail: field('a@example.test'),
		splitMemberEmails: field(['a@example.test', 'b@example.test']),
		shares: { 'a@example.test': 20, 'b@example.test': 30 },
		issues: [],
		status: 'complete'
	};
}
it('compares actual values, ignores ordering, metadata and reverted edits', () => {
	const session = fromServerDrafts([sample('A')]);
	const item = session.items[0];
	item.edited = true;
	const d = item.draft;
	d.splitMemberEmails.value = ['B@example.test', 'a@example.test'];
	d.payerEmail.value = 'A@example.test';
	d.shares = { 'b@example.test': 30, 'A@example.test': 20 };
	d.amount.value = 70;
	d.date.value = '2026-10-02';
	expect(draftChanges(session, [d])).toEqual([['amount', 'date']]);
	d.amount.value = 50;
	d.date.value = '2026-10-01';
	expect(draftChanges(session, [d])).toEqual([[]]);
	d.shares['A@example.test'] = 21;
	expect(draftChanges(session, [d])).toEqual([['shares']]);
});
it('ignores merge totals, hidden and removed drafts, retaining AI indices', () => {
	const session = fromServerDrafts(['A', 'A', 'B', 'C', 'D'].map(sample));
	session.items[2].hidden = true;
	session.items[4].draft.note.value = 'edited';
	const submitted = effectiveDrafts(session).filter((d) => d.note.value !== 'C');
	expect(draftChanges(session, submitted)).toEqual([[], null, null, null, ['note']]);
	delete session.items[4].baseline;
	expect(draftChanges(session, submitted)[4]).toBeNull();
});
it('posts authenticated JSON and silently tolerates HTTP and transport failures', async () => {
	const fetch = vi
		.fn()
		.mockResolvedValueOnce(new Response(null, { status: 204 }))
		.mockResolvedValueOnce(new Response(null, { status: 500 }))
		.mockRejectedValueOnce(new Error('offline'));
	vi.stubGlobal('fetch', fetch);
	const id = crypto.randomUUID();
	const rating = { rating: 'down', path: 'direct' } as const;
	for (let i = 0; i < 3; i++) {
		await expect(sendFeedback(id, rating)).resolves.toBeUndefined();
	}
	expect(fetch).toHaveBeenCalledTimes(3);
	const [url, options] = fetch.mock.calls[0];
	expect(String(url)).toBe('https://semantic.example.test/semantic-entry/' + id + '/feedback');
	expect(options).toMatchObject({
		method: 'POST',
		headers: { Authorization: 'Bearer synthetic', 'Content-Type': 'application/json' },
		body: JSON.stringify(rating)
	});
});

it('does not count implicit equal shares materialized by applying a date edit', () => {
	const d = sample('A');
	delete d.shares;
	const session = fromServerDrafts([d]);
	d.shares = { 'a@example.test': 25, 'b@example.test': 25 };
	d.date.value = '2026-09-30';
	expect(draftChanges(session, [d])).toEqual([['date']]);
});

it('compares summary edits and reversions to the visible unedited merge', () => {
	const session = fromServerDrafts(['A', 'A', 'A'].map(sample));
	session.items[0].hidden = true;
	const summary = effectiveDrafts(session)[0];
	session.groupSummaries[session.items[1].groupId!] = summary;
	summary.note = { ...summary.note, value: 'changed' };
	expect(draftChanges(session, effectiveDrafts(session))).toEqual([null, ['note'], null]);
	summary.note.value = 'A';
	expect(draftChanges(session, effectiveDrafts(session))).toEqual([null, [], null]);
});

it('counts constituent corrections that survive a merge', () => {
	const session = fromServerDrafts(['A', 'B'].map(sample));
	session.items[1].draft.amount.value = 60;
	session.items.forEach((item) => {
		item.groupId = 1;
	});
	expect(draftChanges(session, effectiveDrafts(session))).toEqual([['amount'], null]);
});
