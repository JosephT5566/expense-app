import { expect, it } from 'vitest';
import type { Draft, ExpenseRow } from '@jopie/semantic-entry-contract';
import { buildConversationExport } from './export';
import type { PersistedConversation } from './persisted';
import { toClientDraft } from './drafts';

const me = 'owner@home.test',
	other = 'anna+1@home.test',
	former = 'former@home.test';
const a = 'a@example.test',
	b = 'member-a@example.test',
	c = 'member-b@example.test';
const now = Date.parse('2026-12-14T16:01:00Z');
const input = {
	now,
	currentUserEmail: me,
	members: [
		{ email: other, name: '小安' },
		{ email: me, name: '小安安' }
	],
	categories: [{ id: 'food', name: '餐飲' }]
};
const history = [{ question: '小安付？', answer: me, questionId: 'q', optionId: 'yes' }];
const text = '小安安和小安 ' + other + ' 午餐，安安';
const record: PersistedConversation = {
	v: 1,
	revision: 3,
	conversationId: 'chat',
	startedAt: now - 1000,
	updatedAt: now,
	completed: false,
	phase: 'drafts',
	requestId: 'last',
	conversation: [
		{ role: 'user', text },
		{
			role: 'assistant',
			text: '檢查',
			analysis: other,
			analysisCorrection: '小安',
			drafts: true,
			requestId: 'reply'
		}
	],
	history,
	clarification: null,
	session: null,
	payload: { action: 'analyze', text, requestId: 'last', history, referenceDate: '2026-12-15' },
	text,
	question: '誰？',
	message: '小安',
	analysis: '說明',
	draftHeading: '找到',
	draftAnalysis: '午餐',
	draftRejected: false,
	revised: false
};
const field = { source: 'user', state: 'recognized', confidence: null } as const;
const draft: Draft = {
	draftId: 'one',
	mergedFrom: ['one', 'two'],
	note: { ...field, value: '小安午餐' },
	amount: { ...field, value: 90 },
	currency: { ...field, value: 'TWD' },
	date: { ...field, value: '2026-12-15', defaulted: null },
	categoryId: { ...field, value: 'food' },
	scope: { ...field, value: 'household' },
	payerEmail: { ...field, value: other },
	splitMemberEmails: { ...field, value: [me, other, former] },
	shares: { [me]: 30, [other]: 30, [former]: 30 },
	status: 'complete',
	issues: []
};
const session = {
	items: [
		{ id: 'one', edited: true, hidden: false, draft },
		{
			id: 'two',
			edited: false,
			hidden: true,
			draft: {
				...draft,
				draftId: 'two',
				status: 'incomplete' as const,
				issues: [{ field: 'amount', code: 'invalid' } as const]
			}
		}
	],
	groupSummaries: {}
};
it('exports the edited draft, hidden items, Q&A and a single candidate before revision', () => {
	const source: PersistedConversation = {
		...record,
		session,
		conversation: [...record.conversation, { role: 'user', text: '改成90' }],
		payload: {
			action: 'revise',
			text: '改成90',
			requestId: 'last',
			history,
			drafts: [toClientDraft(draft)]
		}
	};
	const original = structuredClone(source);
	const out = buildConversationExport(source, input);
	const json = JSON.stringify(out, null, 2);
	expect(JSON.parse(json)).toEqual(out);
	expect(source).toEqual(original);
	for (const privateValue of [
		me,
		other,
		former,
		'小安',
		'confidence',
		'revision',
		'aliases',
		'mapping'
	]) {
		expect(json).not.toContain(privateValue);
	}
	expect(out).toMatchObject({
		conversationId: 'chat',
		phase: 'drafts',
		completed: false,
		status: '進行中',
		startedAt: '2026-12-14T16:00:59.000Z',
		updatedAt: '2026-12-14T16:01:00.000Z',
		requestId: 'last',
		conversation: [
			{ text: '本人和成員A ' + b + ' 午餐，安安' },
			{ text: '檢查', analysis: b, analysisCorrection: '成員A', requestId: 'reply' },
			{ text: '改成90' }
		],
		history: [{ question: '成員A付？', answer: a, questionId: 'q', optionId: 'yes' }],
		session: {
			items: [
				{
					edited: true,
					hidden: false,
					draft: {
						mergedFrom: ['one', 'two'],
						status: 'complete',
						payerEmail: { value: b },
						splitMemberEmails: { value: [a, b, c] },
						shares: { [a]: 30, [b]: 30, [c]: 30 }
					}
				},
				{ hidden: true, draft: { issues: [{ field: 'amount', code: 'invalid' }] } }
			]
		},
		payload: { action: 'revise', drafts: [{ payerEmail: { value: b } }] },
		candidates: [
			{
				id: 'chat-1',
				suite: 'model',
				text: out.text,
				context: {
					today: '2026-12-15',
					currentUserEmail: a,
					members: [
						{ id: 'member-a', email: b, name: '成員A' },
						{ id: 'a', email: a, name: '本人' }
					],
					categories: input.categories
				},
				expected: {
					edited: true,
					status: 'valid',
					fields: {
						note: '成員A午餐',
						amount: 90,
						payer_email: b,
						ts: '2026-12-14T16:00:00.000Z'
					}
				}
			}
		]
	});
});
it('links saved results to the corresponding analyze turn and strips clarification internals', () => {
	const expense: ExpenseRow = {
		id: 'id',
		payer_email: me,
		shares_json: { [other]: 90 },
		amount: 90,
		note: '小安',
		currency: 'TWD',
		scope: 'household',
		ts: 'date',
		created_at: 'date',
		updated_at: 'date',
		meta: JSON.stringify({ model: 'private', route: 'hidden', confidence: 0.7 }),
		is_settled: false
	};
	const out = buildConversationExport(
		{
			...record,
			phase: 'created',
			completed: true,
			conversation: [
				{ role: 'user', text },
				{
					role: 'assistant',
					text: '誰？',
					answer: '小安',
					options: [{ id: 'yes', label: other }],
					optionId: 'yes'
				},
				{ role: 'user', text: other },
				{ role: 'assistant', text: '完成', expenses: [expense] }
			],
			clarification: {
				status: 'needs_input',
				requestId: 'q',
				question: '小安？',
				issues: [],
				resumeToken: 'v1.test.private.sig'
			}
		},
		input
	);
	expect(out.status).toBe('已完成');
	expect(out.clarification).toMatchObject({ question: '成員A？' });
	expect(out.clarification).not.toHaveProperty('issues');
	expect(out.clarification).not.toHaveProperty('resumeToken');
	expect(JSON.stringify(out)).not.toContain('v1.test.private.sig');
	expect(out.conversation).toMatchObject([
		{},
		{ answer: '成員A', options: [{ label: b }] },
		{},
		{ expenses: [{ payer_email: a, shares_json: { [b]: 90 } }] }
	]);
	expect(JSON.stringify(out)).not.toMatch(/meta|"model":|route|confidence|private/);
	expect(out.candidates).toHaveLength(1);
	expect(out.candidates[0]).toMatchObject({
		text: out.text,
		expected: {
			fields: { payer_email: a, shares_json: { [b]: 90 }, note: '成員A', amount: 90 }
		}
	});
});
it('treats a scheduledExpense turn as ending an analyze turn so subsequent inputs become candidates', () => {
	const out = buildConversationExport(
		{
			...record,
			conversation: [
				{ role: 'user', text: '10/25 訂金 3000' },
				{
					role: 'assistant',
					text: '已建立排程',
					scheduledExpense: {
						id: 'sched-1',
						owner_email: me,
						payer_email: me,
						note: '訂金',
						amount: 3000,
						currency: 'TWD',
						scheduled_for: '2026-10-25T00:00:00+08:00',
						timezone: 'Asia/Taipei',
						scope: 'personal',
						shares_json: { [me]: 3000 },
						category_id: 'cat-1',
						kind: 'one_time',
						recurrence_rule: null,
						recurrence_weekday: null,
						recurrence_month_day: null,
						status: 'pending',
						created_expense_id: null,
						created_at: 'date',
						updated_at: 'date'
					}
				},
				{ role: 'user', text: '午餐 150' },
				{
					role: 'assistant',
					text: '完成',
					expenses: [
						{
							id: 'exp-1',
							payer_email: me,
							shares_json: { [me]: 150 },
							amount: 150,
							note: '午餐',
							currency: 'TWD',
							scope: 'personal',
							ts: 'date',
							created_at: 'date',
							updated_at: 'date',
							meta: '',
							is_settled: true
						}
					]
				}
			]
		},
		input
	);
	expect(out.candidates).toHaveLength(2);
	expect(out.candidates[0].text).toBe('10/25 訂金 3000');
	expect(out.candidates[1]).toMatchObject({
		text: '午餐 150',
		expected: { fields: { note: '午餐', amount: 150 } }
	});
});
it('removes receipt paths even in nested notes and answers, retaining only image count', () => {
	const path = 'private/receipt-one.jpg',
		second = 'private/receipt-two.jpg';
	const out = buildConversationExport(
		{
			...record,
			conversation: [{ role: 'user', text: '收據', imagePaths: [path], imageCount: 1 }],
			session: {
				items: [
					{
						...session.items[0],
						draft: { ...draft, note: { ...field, value: 'receipt ' + path } }
					}
				],
				groupSummaries: {}
			},
			payload: {
				action: 'analyze',
				requestId: 'last',
				images: [second],
				history: [{ question: path, answer: second }]
			}
		},
		{ ...input, now: now + 86400000 }
	);
	expect(out.status).toBe('已過期');
	expect(out.conversation).toEqual([{ role: 'user', text: '收據', imageCount: 1 }]);
	expect(out.candidates).toEqual([]);
	expect(out.payload).not.toHaveProperty('images');
	for (const token of [path, second, 'imagePaths']) {
		expect(JSON.stringify(out)).not.toContain(token);
	}
});

it.each([false, true])('skips committed revisions with later analysis %s', (later) => {
	const out = buildConversationExport(
		{
			...record,
			session: null,
			phase: 'created',
			payload: later
				? { action: 'analyze', requestId: 'next', text: '晚餐' }
				: { action: 'commit', requestId: 'last', drafts: [toClientDraft(draft)] },
			conversation: [
				{ role: 'user', text },
				{ role: 'user', text: '改成90' },
				{
					role: 'assistant',
					text: '完成',
					requestId: 'last',
					expenses: [
						{
							id: 'id',
							payer_email: me,
							shares_json: { [me]: 90 },
							amount: 90,
							note: '午餐',
							currency: 'TWD',
							scope: 'personal',
							ts: 'date',
							created_at: 'date',
							updated_at: 'date',
							meta: '',
							is_settled: true
						}
					]
				},
				...(later ? [{ role: 'user' as const, text: '晚餐' }] : [])
			]
		},
		input
	);
	expect(out.candidates).toMatchObject([
		{ text: out.text, expected: { fields: { amount: 90 } } },
		...(later ? [{ text: '晚餐' }] : [])
	]);
});

it('scrubs unlisted upload paths in answers', () => {
	const path = 'uploads/owner/07274198-9062-4814-8a6c-e1463645606c.webp';
	const out = buildConversationExport(
		{ ...record, history: [{ question: '圖？', answer: '看 ' + path }] },
		input
	);
	expect(out.history).toEqual([{ question: '圖？', answer: '看 [image]' }]);
});
it('uses the same aliases for structured email variants', () => {
	const mixed = {
		...draft,
		payerEmail: { ...field, value: other.toUpperCase() },
		shares: { [me.toUpperCase()]: 90 }
	};
	const out = buildConversationExport(
		{ ...record, session: { ...session, items: [{ ...session.items[0], draft: mixed }] } },
		input
	);
	expect(out.candidates[0].expected).toMatchObject({
		fields: { payer_email: b, shares_json: { [a]: 90 } }
	});
});
it('omits expected for incomplete, missing-field and multiple drafts', () => {
	const first = session.items[0];
	for (const items of [
		[{ ...session.items[1], hidden: false }],
		[{ ...first, draft: { ...draft, amount: { ...field, value: null } } }],
		[first, { ...first, id: 'two' }]
	]) {
		const out = buildConversationExport({ ...record, session: { ...session, items } }, input);
		expect(out.candidates[0]).not.toHaveProperty('expected');
	}
});
