import { afterEach, expect, it, vi } from 'vitest';
import { parseStreamEvent, parseStreamEventV3 } from '@jopie/semantic-entry-contract';
vi.mock('$env/dynamic/public', () => ({
	env: { PUBLIC_SEMANTIC_ENTRY_URL: 'https://semantic.example.test' }
}));
vi.mock('$lib/supabase/supabaseClient', () => ({
	supabase: {
		auth: {
			getSession: vi.fn(async () => ({
				data: { session: { access_token: 'synthetic' } },
				error: null
			}))
		}
	}
}));
import { submitSemanticEntry } from './semantic-entry.fetcher';
const id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const correction = { requestId: id, text: '更正分類' };
const result = {
	status: 'rejected',
	requestId: id,
	issues: [{ field: 'categoryId', code: 'missing' }]
};
const frame = (event: string, body: unknown) =>
	`event: ${event}\ndata: ${JSON.stringify(body)}\n\n`;
function stream(parts: string[]) {
	vi.stubGlobal(
		'fetch',
		vi.fn(
			async () =>
				new Response(parts.join(''), { headers: { 'Content-Type': 'text/event-stream' } })
		)
	);
}
afterEach(() => vi.unstubAllGlobals());
it('parses complete correction text with an independent Unicode budget in both versions', () => {
	for (const parse of [parseStreamEvent, parseStreamEventV3]) {
		expect(parse('analysis_correction', { ...correction, text: '🍜'.repeat(200) })).toEqual({
			type: 'analysis_correction',
			requestId: id,
			text: '🍜'.repeat(200)
		});
	}
});
it.each(['', '🍜'.repeat(201), '\uD800', 42, null])(
	'rejects invalid correction text %s',
	(text) => {
		for (const parse of [parseStreamEvent, parseStreamEventV3]) {
			expect(() => parse('analysis_correction', { ...correction, text })).toThrow();
		}
	}
);
it.each([{ ...correction, requestId: 'bad' }, { ...correction, seq: 0 }, { requestId: id }])(
	'rejects malformed correction payload',
	(body) => {
		expect(() => parseStreamEventV3('analysis_correction', body)).toThrow();
	}
);
it('delivers original analysis and correction separately without sending either in the request', async () => {
	stream([
		frame('analysis_delta', { requestId: id, seq: 0, text: '🍜'.repeat(200) }),
		frame('analysis_correction', correction),
		frame('result', result)
	]);
	const analysis = vi.fn();
	const corrected = vi.fn();
	expect(
		await submitSemanticEntry(
			{ action: 'analyze', requestId: id, text: '午餐100' },
			undefined,
			undefined,
			analysis,
			corrected
		)
	).toEqual(result);
	expect(analysis).toHaveBeenCalledTimes(1);
	expect(corrected).toHaveBeenCalledExactlyOnceWith(correction);
	expect(JSON.parse(vi.mocked(fetch).mock.calls[0][1]!.body as string)).toEqual({
		action: 'analyze',
		requestId: id,
		text: '午餐100'
	});
});
it.each(['duplicate', 'persisting', 'result', 'mismatch'])(
	'rejects correction stream violation: %s',
	async (kind) => {
		const parts =
			kind === 'duplicate'
				? [
						frame('analysis_correction', correction),
						frame('analysis_correction', correction)
					]
				: kind === 'persisting'
					? [
							frame('persisting', { status: 'persisting', requestId: id }),
							frame('analysis_correction', correction)
						]
					: kind === 'result'
						? [frame('result', result), frame('analysis_correction', correction)]
						: [
								frame('analysis_correction', {
									...correction,
									requestId: 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
								})
							];
		stream([...parts, frame('result', result)]);
		await expect(
			submitSemanticEntry({ action: 'analyze', requestId: id, text: '午餐100' })
		).rejects.toMatchObject({ code: 'invalid_response', persisting: kind === 'persisting' });
	}
);
