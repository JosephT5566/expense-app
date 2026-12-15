import type { Draft, ExpenseRow } from '@jopie/semantic-entry-contract';
import { taiwanDayBoundsISO, toISODateOnly } from '$lib/utils/dates';
import { effectiveDrafts } from './drafts';
import { summarizeConversation, type PersistedConversation } from './persisted';

type ExportContext = {
	currentUserEmail: string;
	members: { email: string; name: string }[];
	categories: { id: string; name: string }[];
	now: number;
};

function draftFields(d: Draft) {
	return {
		note: d.note.value,
		amount: d.amount.value,
		currency: d.currency.value,
		scope: d.scope.value,
		category_id: d.categoryId.value,
		payer_email: d.payerEmail.value,
		shares_json: d.shares,
		ts: d.date.value ? taiwanDayBoundsISO(d.date.value).from : undefined
	};
}
function savedFields({
	note,
	amount,
	currency,
	scope,
	category_id,
	payer_email,
	shares_json,
	ts,
	is_settled
}: ExpenseRow) {
	return { note, amount, currency, scope, category_id, payer_email, shares_json, ts, is_settled };
}

function expected(results: Record<string, unknown>[], edited: boolean) {
	// Model cases describe one expense. Only assert fields shared by all visible results.
	const fields = Object.fromEntries(
		Object.entries(results[0]).filter(
			([key, value]) =>
				value != null &&
				results.every((row) => JSON.stringify(row[key]) === JSON.stringify(value))
		)
	);
	return { status: 'valid', fields, ...(edited ? { edited: true } : {}) };
}

function memberSuffix(index: number): string {
	return (
		(index >= 26 ? memberSuffix(Math.floor(index / 26) - 1) : '') +
		String.fromCharCode(97 + (index % 26))
	);
}

export function buildConversationExport(record: PersistedConversation, input: ExportContext) {
	const {
		conversationId,
		startedAt,
		updatedAt,
		completed,
		phase,
		requestId,
		history,
		clarification,
		session,
		payload,
		text,
		question,
		message,
		analysis,
		draftHeading,
		draftAnalysis,
		draftRejected,
		revised
	} = record;
	const aliases = new Map<string, string>();
	const names = new Map<string, string>();
	let next = 0;
	function member(email: string) {
		let id = aliases.get(email);
		if (!id) {
			id = email === input.currentUserEmail ? 'a' : 'member-' + memberSuffix(next++);
			aliases.set(email, id);
		}
		return {
			id,
			email: id + '@example.test',
			name: id === 'a' ? '本人' : '成員' + id.slice(7).toUpperCase()
		};
	}
	const me = member(input.currentUserEmail);
	const members = input.members.map(({ email, name }) => {
		const alias = member(email);
		if (name && !names.has(name)) {
			names.set(name, alias.name);
		}
		return alias;
	});
	if (!members.some((m) => m.id === me.id)) {
		members.unshift(me);
	}
	const paths = [
		...new Set(
			[
				...record.conversation.flatMap((turn) => turn.imagePaths ?? []),
				...(payload?.images ?? [])
			].filter(Boolean)
		)
	];
	const drafts = session ? effectiveDrafts(session) : [];
	for (const draft of [
		...(session?.items.map((item) => item.draft) ?? []),
		...Object.values(session?.groupSummaries ?? {}),
		...(payload?.drafts ?? [])
	]) {
		if (draft.payerEmail.value) {
			member(draft.payerEmail.value);
		}
		draft.splitMemberEmails.value?.forEach(member);
		Object.keys(draft.shares ?? {}).forEach(member);
	}
	for (const expense of record.conversation.flatMap((turn) => turn.expenses ?? [])) {
		member(expense.payer_email);
		Object.keys(expense.shares_json).forEach(member);
	}
	const replacements = new Map([
		...names,
		...Array.from(aliases, ([email, id]) => [email, id + '@example.test'] as const),
		...paths.map((path) => [path, '[image]'] as const)
	]);
	const pattern = new RegExp(
		[...replacements.keys()]
			.filter(Boolean)
			.sort((a, b) => b.length - a.length)
			.map((s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
			.join('|'),
		'g'
	);
	function clean(value: unknown, key = ''): unknown {
		if (typeof value === 'string') {
			if (
				[
					'text',
					'question',
					'answer',
					'analysis',
					'analysisCorrection',
					'message',
					'draftAnalysis',
					'draftHeading',
					'label',
					'note',
					'notes',
					'meta',
					'purpose',
					'name'
				].includes(key)
			) {
				return value.replace(pattern, (match) => replacements.get(match) ?? match);
			}
			if (aliases.has(value)) {
				return member(value).email;
			}
			return paths.reduce((s, path) => s.replaceAll(path, '[image]'), value);
		}
		if (Array.isArray(value)) {
			return value.map((item) => clean(item, key));
		}
		if (value && typeof value === 'object') {
			return Object.fromEntries(
				Object.entries(value)
					.filter(
						([k, v]) =>
							v !== undefined &&
							![
								'confidence',
								'updated',
								'imagePaths',
								'images',
								'model',
								'promptVersion',
								'raw',
								'route',
								'metadata'
							].includes(k)
					)
					.map(([k, v]) => [
						key === 'shares' || key === 'shares_json' ? member(k).email : k,
						clean(v, key === 'note' && k === 'value' ? 'note' : k)
					])
			);
		}
		return value;
	}
	const context = {
		today: toISODateOnly(new Date(startedAt + 8 * 3600_000)),
		currentUserEmail: me.email,
		members,
		categories: input.categories.map(({ id, name }) => ({ id, name: clean(name, 'name') }))
	};
	const conversation = record.conversation.map((turn) => {
		const {
			role,
			text,
			requestId,
			analysis,
			analysisCorrection,
			answer,
			options,
			optionId,
			drafts: hasDrafts,
			expenses,
			imageCount,
			imagePaths
		} = turn;
		return {
			role,
			text,
			requestId,
			analysis,
			analysisCorrection,
			answer,
			options,
			optionId,
			drafts: hasDrafts,
			expenses,
			imageCount: imageCount ?? imagePaths?.length
		};
	});
	// A successful commit removes the draft marker. In that final batch only the
	// original message and clarification answers were analyze requests.
	let batchStart = conversation.length;
	if (payload?.action === 'commit') {
		batchStart = 0;
		for (const [index, turn] of conversation.entries()) {
			if (turn.expenses?.length && turn.requestId !== payload.requestId) {
				batchStart = index + 1;
			}
		}
	}
	const analyze: number[] = [];
	for (const [index, turn] of conversation.entries()) {
		if (turn.drafts) {
			break;
		}
		if (turn.role !== 'user' || turn.text === '重試同一請求') {
			continue;
		}
		if (
			index >= batchStart &&
			(analyze.at(-1) ?? -1) >= batchStart &&
			conversation[index - 1]?.answer === undefined
		) {
			continue;
		}
		analyze.push(index);
	}
	const candidates = analyze.flatMap((index, i) => {
		const turn = conversation[index];
		if (turn.imageCount || !turn.text.trim() || (i === analyze.length - 1 && payload?.images)) {
			return [];
		}
		const responses = conversation.slice(index + 1, analyze[i + 1]);
		const useDrafts = i === analyze.length - 1 && session !== null;
		const results = useDrafts
			? drafts.map(draftFields)
			: responses.flatMap((t) => t.expenses ?? []).map(savedFields);
		const edited = !!useDrafts && !!session?.items.some((item) => item.edited && !item.hidden);
		return [
			{
				id: conversationId + '-' + (index + 1),
				suite: 'model',
				text: clean(turn.text, 'text'),
				context,
				...(results.length ? { expected: clean(expected(results, edited)) } : {})
			}
		];
	});
	return {
		conversationId,
		startedAt: new Date(startedAt).toISOString(),
		updatedAt: new Date(updatedAt).toISOString(),
		completed,
		phase,
		requestId,
		status: summarizeConversation(record, input.now).status,
		conversation: clean(conversation),
		history: clean(history),
		clarification: clarification && clean({ ...clarification, issues: undefined }),
		session: clean(session),
		payload:
			payload &&
			clean({
				action: payload.action,
				requestId: payload.requestId,
				text: payload.text,
				history: payload.history,
				drafts: payload.drafts,
				referenceDate: payload.referenceDate
			}),
		text: clean(text, 'text'),
		question: clean(question, 'question'),
		message: clean(message, 'message'),
		analysis: clean(analysis, 'analysis'),
		draftHeading: clean(draftHeading, 'draftHeading'),
		draftAnalysis: clean(draftAnalysis, 'draftAnalysis'),
		draftRejected,
		revised,
		candidates
	};
}
