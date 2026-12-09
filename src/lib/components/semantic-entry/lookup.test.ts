import { readFileSync } from 'node:fs';
import { transpile } from 'typescript';
import { expect, it, vi } from 'vitest';

// Execute the component's actual local functions; the Node harness has no DOM renderer.
const source = readFileSync(new URL('./SemanticEntryContent.svelte', import.meta.url), 'utf8');
const functions = source.slice(
	source.indexOf('\tfunction forgetPending('),
	source.indexOf('\tasync function deletePending(')
);

it.each(['completed', 'failed', 'not_found', 'unrelated'])(
	'manual status lookup preserves matching summaries: %s',
	async (outcome) => {
		const chat = {
			accountId: 'owner',
			lookupEpoch: 0,
			lookupControllers: [],
			lookingUp: new Map(),
			lookupErrors: new Map(),
			phase: 'uncertain',
			focusedId: 'request',
			pendingItems: [],
			analysis: '原分析',
			analysisCorrection: '更正分類',
			conversation: []
		};
		const getSemanticEntryStatus = vi.fn(async () => {
			expect(chat.analysis).toBe('原分析');
			expect(chat.analysisCorrection).toBe('更正分類');
			if (outcome === 'failed') {
				throw new Error('offline');
			}
			return outcome === 'not_found' ? null : { expenses: [] };
		});
		const lookup = new Function(
			'chat',
			'getSemanticEntryStatus',
			'applyCreated',
			'clearPending',
			'attempts',
			'closeTray',
			'get',
			'user',
			'pending',
			'lookupMessage',
			transpile(
				`let expandedId = null; let followLatest = false; ${functions}; return lookup;`
			)
		)(
			chat,
			getSemanticEntryStatus,
			async () => '已完成',
			vi.fn(),
			new Map(),
			vi.fn(),
			() => ({ id: 'owner' }),
			{},
			{},
			() => '連線失敗'
		);
		const result = await lookup(outcome === 'unrelated' ? 'other' : 'request', 'query');
		expect(result).toBe(outcome === 'unrelated' ? 'completed' : outcome);
		if (outcome === 'completed') {
			expect(chat.conversation).toEqual([
				expect.objectContaining({ analysis: '原分析', analysisCorrection: '更正分類' })
			]);
			expect(chat.analysis).toBe('');
			expect(chat.analysisCorrection).toBe('');
		} else {
			expect(chat.analysis).toBe('原分析');
			expect(chat.analysisCorrection).toBe('更正分類');
			if (outcome === 'unrelated') {
				expect(chat.conversation).toEqual([
					expect.not.objectContaining({ analysis: '原分析' })
				]);
			}
		}
	}
);
