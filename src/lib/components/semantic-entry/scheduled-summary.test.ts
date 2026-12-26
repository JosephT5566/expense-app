import { readFileSync } from 'node:fs';
import { transpile } from 'typescript';
import { describe, expect, it, vi } from 'vitest';
import {
	parseResponseV3,
	parseStatusResponseV3,
	type ScheduledExpenseRow
} from '@jopie/semantic-entry-contract';
import { parseConversation, type PersistedConversation } from './persisted';

const REQUEST_ID = '11111111-1111-4111-8111-111111111111';
const CONV_ID = '22222222-2222-4222-8222-222222222222';
const CAT_ID = '33333333-3333-4333-8333-333333333333';

const ONE_TIME_ROW: ScheduledExpenseRow = {
	id: '44444444-4444-4444-8444-444444444444',
	owner_email: 'a@example.test',
	payer_email: 'a@example.test',
	note: '訂金',
	amount: 3000,
	currency: 'TWD',
	scheduled_for: '2027-01-15T00:00:00+08:00',
	timezone: 'Asia/Taipei',
	scope: 'personal',
	shares_json: { 'a@example.test': 3000 },
	category_id: CAT_ID,
	kind: 'one_time',
	recurrence_rule: null,
	recurrence_weekday: null,
	recurrence_month_day: null,
	status: 'pending',
	created_expense_id: null,
	created_at: '2026-12-26T00:00:00Z',
	updated_at: '2026-12-26T00:00:00Z'
};

const RECURRING_ROW: ScheduledExpenseRow = {
	...ONE_TIME_ROW,
	id: '55555555-5555-4555-8555-555555555555',
	note: '房租',
	amount: 18000,
	scheduled_for: '2027-01-05T00:00:00+08:00',
	shares_json: { 'a@example.test': 18000 },
	kind: 'recurring',
	recurrence_rule: 'monthly',
	recurrence_month_day: 5
};

const METADATA = {
	model: 'gemini-3.5-flash-lite',
	promptVersion: 'semantic-entry-v15-scheduled',
	inputTokens: 100,
	outputTokens: 50,
	elapsedMs: 420
};

describe('scheduled_created contract parsing', () => {
	it('parses valid scheduled_created response and status completion', () => {
		const response = parseResponseV3({
			status: 'scheduled_created',
			requestId: REQUEST_ID,
			scheduledExpense: ONE_TIME_ROW,
			replayed: false,
			metadata: METADATA
		});
		expect(response.status).toBe('scheduled_created');

		const status = parseStatusResponseV3({
			status: 'completed',
			requestId: REQUEST_ID,
			scheduledExpense: RECURRING_ROW,
			replayed: true
		});
		expect(status.status).toBe('completed');
		expect('scheduledExpense' in status && status.scheduledExpense.note).toBe('房租');
	});

	it('rejects malformed scheduledExpense rows', () => {
		for (const bad of [
			{ ...ONE_TIME_ROW, status: 'confirmed' },
			{ ...ONE_TIME_ROW, timezone: 'UTC' },
			{ ...ONE_TIME_ROW, recurrence_rule: 'daily' },
			{ ...RECURRING_ROW, recurrence_month_day: null },
			{ ...ONE_TIME_ROW, extra: true }
		]) {
			expect(() =>
				parseResponseV3({
					status: 'scheduled_created',
					requestId: REQUEST_ID,
					scheduledExpense: bad,
					replayed: false,
					metadata: METADATA
				})
			).toThrow();
		}
	});
});

describe('ScheduledSummary Option B markup requirements', () => {
	const svelteSource = readFileSync(
		new URL('./ScheduledSummary.svelte', import.meta.url),
		'utf8'
	);

	it('includes Option B header, footer, base-path-aware link, and omits duplicate date on recurring', () => {
		expect(svelteSource).toContain('已建立排程');
		expect(svelteSource).toContain('尚未計入支出');
		expect(svelteSource).toContain('前往預定支出');
		expect(svelteSource).toContain("resolve('/scheduled')");
		// Only one_time renders the right-side "預定日期" subtitle; recurring omits duplicate date.
		expect(svelteSource).toContain("{#if scheduledExpense.kind === 'one_time'}");
		expect(svelteSource).toContain('預定日期');
		expect(svelteSource).not.toContain('下次 ');
	});
});

describe('scheduled creation store reload and expensesStore isolation', () => {
	const contentSource = readFileSync(
		new URL('./SemanticEntryContent.svelte', import.meta.url),
		'utf8'
	);

	it('acceptScheduled reloads pending scheduled expenses and never touches expensesStore', async () => {
		const start = contentSource.indexOf('\tasync function acceptScheduled(');
		const end = contentSource.indexOf('\t// Apply a created result', start);
		const fnSource = contentSource.slice(start, end);

		const loadPending = vi.fn(async () => {});
		const upsertOne = vi.fn();
		const chat = {
			lastRequestId: REQUEST_ID,
			focusedId: REQUEST_ID,
			failedAttempt: null,
			retainedCommit: null,
			session: null,
			revised: false,
			serverDraftIssues: {},
			analysis: '',
			analysisCorrection: '',
			conversation: [] as Record<string, unknown>[],
			attempt: null,
			history: [],
			question: '',
			clarification: null,
			selectedOption: '',
			reply: '',
			text: '',
			message: '',
			phase: 'processing',
			completionFeedback: () => ({
				feedbackTargetRequestId: REQUEST_ID,
				feedbackRating: null
			}),
			removeDraftCards: vi.fn()
		};

		const acceptScheduled = new Function(
			'stillCurrent',
			'scheduledExpensesStore',
			'expensesStore',
			'chat',
			'clearPending',
			'attempts',
			'clearImages',
			transpile(`let editingDrafts = false; ${fnSource}; return acceptScheduled;`)
		)(() => true, { loadPending }, { upsertOne }, chat, vi.fn(), new Map(), vi.fn());

		await acceptScheduled({ scheduledExpense: ONE_TIME_ROW, replayed: false }, 1, 'owner-1');

		expect(loadPending).toHaveBeenCalledWith({ force: true });
		expect(upsertOne).not.toHaveBeenCalled();
		expect(chat.conversation).toHaveLength(1);
		expect(chat.conversation[0].scheduledExpense).toEqual(ONE_TIME_ROW);
		expect(chat.conversation[0].expenses).toBeUndefined();
		expect(chat.phase).toBe('input');
	});

	it('pending tray lookup handles scheduledExpense completion without touching expensesStore', async () => {
		const functions = contentSource.slice(
			contentSource.indexOf('\tfunction forgetPending('),
			contentSource.indexOf('\tasync function deletePending(')
		);
		const loadPending = vi.fn(async () => {});
		const applyCreated = vi.fn();
		const chat = {
			accountId: 'owner',
			lookupEpoch: 0,
			lookupControllers: [],
			lookingUp: new Map(),
			lookupErrors: new Map(),
			phase: 'uncertain',
			focusedId: REQUEST_ID,
			pendingItems: [],
			completionFeedback: () => ({}),
			analysis: '',
			analysisCorrection: '',
			conversation: [] as Record<string, unknown>[]
		};
		const lookup = new Function(
			'chat',
			'getSemanticEntryStatus',
			'scheduledExpensesStore',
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
			async () => ({ scheduledExpense: RECURRING_ROW, replayed: true }),
			{ loadPending },
			applyCreated,
			vi.fn(),
			new Map(),
			vi.fn(),
			() => ({ id: 'owner' }),
			{},
			{},
			() => '連線失敗'
		);

		const outcome = await lookup(REQUEST_ID, 'query');
		expect(outcome).toBe('completed');
		expect(loadPending).toHaveBeenCalledWith({ force: true });
		expect(applyCreated).not.toHaveBeenCalled();
		expect(chat.conversation).toHaveLength(1);
		expect(chat.conversation[0].scheduledExpense).toEqual(RECURRING_ROW);
	});
});

describe('persisted conversation scheduledExpense and legacy tolerance', () => {
	const now = Date.UTC(2026, 11, 26, 6, 0, 0);
	const base: PersistedConversation = {
		v: 1,
		conversationId: CONV_ID,
		revision: 1,
		startedAt: now - 10_000,
		updatedAt: now - 1_000,
		completed: false,
		phase: 'created',
		requestId: REQUEST_ID,
		payload: {
			action: 'analyze',
			requestId: REQUEST_ID,
			text: '1/15 訂金 3000'
		},
		conversation: [
			{ role: 'user', text: '1/15 訂金 3000' },
			{
				role: 'assistant',
				text: '',
				requestId: REQUEST_ID,
				scheduledExpense: ONE_TIME_ROW
			}
		],
		history: [],
		clarification: null,
		session: null,
		text: '',
		question: '',
		message: '',
		analysis: '',
		draftHeading: '',
		draftAnalysis: '',
		draftRejected: false,
		revised: false
	};

	it('persists and parses turns with scheduledExpense', () => {
		const parsed = parseConversation(base, now);
		expect(parsed).not.toBeNull();
		expect(parsed?.conversation[1].scheduledExpense).toEqual(ONE_TIME_ROW);
	});

	it('tolerates older stored conversations without scheduledExpense', () => {
		const legacy = {
			...base,
			conversation: [
				{ role: 'user', text: '今天午餐100' },
				{ role: 'assistant', text: '已新增' }
			]
		};
		const parsed = parseConversation(legacy, now);
		expect(parsed).not.toBeNull();
		expect(parsed?.conversation[1].scheduledExpense).toBeUndefined();
	});
});
