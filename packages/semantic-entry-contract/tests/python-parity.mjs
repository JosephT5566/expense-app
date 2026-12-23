// Node is used only to exercise the actual browser validator against Python outputs.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import {
	parseUploadRequest,
	parseReadImageResponse,
	parseDraftV3,
	parseRequestV3,
	parseResponseV3,
	parseStatusResponseV3,
	parseStreamEventV3,
	loadJsonV3,
	parseRequest,
	parseResponse,
	parseStatusResponse,
	parseStreamEvent
} from '../src/index.ts';
const service = fileURLToPath(new URL('../../../services/semantic-entry/', import.meta.url));
const python = process.env.SEMANTIC_TEST_PYTHON ?? `${service}.venv/bin/python`;
const cases = JSON.parse(
	execFileSync(python, ['tests/export_contract.py'], { cwd: service, encoding: 'utf8' })
);
for (const item of cases.requests) {
	if (item.invalid) {
		assert.throws(() => parseRequest(item.raw));
	} else {
		const parsed = parseRequest(item.raw);
		assert.deepEqual(parsed, item.parsed);
		const payload = parsed.referenceDate
			? `v3\n${JSON.stringify({ text: parsed.text, history: parsed.history ?? [], referenceDate: parsed.referenceDate })}`
			: parsed.history
				? `v2\n${JSON.stringify({ text: parsed.text, history: parsed.history })}`
				: `v1\n${parsed.text}`;
		assert.equal(createHash('sha256').update(payload).digest('hex'), item.hash);
	}
}
for (const item of cases.responses) {
	if (item.body.issues?.some((issue) => issue.code === 'unconfirmed')) {
		assert.deepEqual(parseResponseV3(item.body), item.body);
		for (const parse of [parseResponse, parseResponseV3]) {
			assert.throws(() =>
				parse({
					...item.body,
					issues: item.body.issues.map((issue) => ({ ...issue, code: 'invented' }))
				})
			);
		}
	}
	const parsed =
		item.kind === 'response' ? parseResponse(item.body) : parseStatusResponse(item.body);
	assert.deepEqual(parsed, item.body);
}
for (const item of cases.streams) {
	assert.deepEqual(
		parseStreamEvent(item.event, item.body),
		item.event === 'result'
			? { type: 'result', result: item.body }
			: item.event === 'analysis_delta'
				? { type: 'analysis_delta', ...item.body }
				: { type: 'persisting', requestId: item.body.requestId }
	);
}
console.log(
	`Python/browser contract parity: ${cases.requests.length} requests and ${cases.responses.length} HTTP responses and ${cases.streams.length} SSE events passed`
);
// Preserve malformed-response checks previously hosted in the Node backend suite.
const id = cases.requests[0].parsed.requestId;
assert.throws(() =>
	parseResponse({ status: 'created', requestId: id, expense: {}, replayed: false, metadata: {} })
);
assert.throws(() =>
	parseResponse({
		status: 'rejected',
		requestId: id,
		issues: [{ field: 'amount', code: 'invented' }]
	})
);
assert.throws(() =>
	parseStatusResponse({ status: 'completed', requestId: id, expense: {}, replayed: true })
);

assert.throws(() => parseStreamEvent('persisting', { status: 'persisting', requestId: 'bad' }));
assert.throws(() => parseStreamEvent('error', { error: { code: 'x', uncertain: 'false' } }));
assert.throws(() => parseStreamEvent('invented', {}));
assert.throws(() =>
	parseResponse({
		status: 'needs_input',
		requestId: id,
		question: 'q'.repeat(301),
		issues: [{ field: 'amount', code: 'missing' }]
	})
);

for (const body of [
	{ requestId: 'bad', seq: 0, text: '午餐' },
	{ requestId: id, seq: -1, text: '午餐' },
	{ requestId: id, seq: 0.5, text: '午餐' },
	{ requestId: id, seq: 0, text: '' },
	{ requestId: id, seq: 0, text: '🍜'.repeat(201) },
	{ requestId: id, seq: 0, text: '\uD800' },
	{ requestId: id, seq: 0, text: '午餐', extra: true }
]) {
	assert.throws(() => parseStreamEvent('analysis_delta', body));
}

const correctionVectors = [
	{ requestId: id, text: '更正分類' },
	{ requestId: id, text: '🍜'.repeat(200) },
	{ requestId: id, text: '' },
	{ requestId: id, text: '🍜'.repeat(201) },
	{ requestId: id, text: '\uD800' },
	{ requestId: id, text: 42 },
	{ requestId: id, text: null },
	{ requestId: id },
	{ requestId: 'bad', text: '更正' },
	{ requestId: id, text: '更正', seq: 0 }
];
const correctionCases = JSON.parse(
	execFileSync(
		python,
		[
			'-c',
			`
import json, sys
from semantic_entry.contracts import parse_stream_event_v3
results = []
for raw in json.load(sys.stdin):
    try:
        results.append({"parsed": parse_stream_event_v3("analysis_correction", raw)})
    except (ValueError, TypeError):
        results.append({"invalid": True})
print(json.dumps(results))
`
		],
		{ cwd: service, input: JSON.stringify(correctionVectors), encoding: 'utf8' }
	)
);
for (const [index, body] of correctionVectors.entries()) {
	for (const parse of [parseStreamEvent, parseStreamEventV3]) {
		if (index < 2) {
			assert.deepEqual(parse('analysis_correction', body), correctionCases[index].parsed);
		} else {
			assert.equal(correctionCases[index].invalid, true);
			assert.throws(() => parse('analysis_correction', body));
		}
	}
}
console.log(`Python/browser analysis_correction parity: ${correctionCases.length} vectors passed`);

const clientDraftHashes = new Map();

// Includes conversationStartedAt offset/calendar acceptance and rejection on all V3 actions.
// V3 cases have independent expected acceptance/rejection in the Python fixture.
for (const item of cases.v3) {
	const parse = () =>
		item.kind === 'stream'
			? parseStreamEventV3(item.event, item.raw)
			: {
					request: parseRequestV3,
					draft: parseDraftV3,
					response: parseResponseV3,
					status: parseStatusResponseV3
				}[item.kind](item.raw);
	if (item.invalid) {
		assert.throws(parse, item.name);
	} else {
		const parsed = parse();
		assert.deepEqual(parsed, item.parsed, item.name);
		if (item.kind === 'request' && Object.hasOwn(item.raw, 'conversationStartedAt')) {
			assert.equal(parsed.conversationStartedAt, item.raw.conversationStartedAt, item.name);
		}
		if (item.kind === 'request') {
			assert.throws(() => parseRequest(item.raw));
			for (const draft of parsed.drafts ?? []) {
				for (const key of ['status', 'issues', 'updated']) {
					assert.equal(Object.hasOwn(draft, key), false, item.name);
				}
			}
			let payload;
			if (parsed.images || parsed.drafts) {
				const drafts = parsed.drafts ?? [];
				payload = `v4\n${JSON.stringify({ action: parsed.action, text: parsed.text ?? '', history: parsed.history ?? [], referenceDate: parsed.referenceDate ?? null, images: item.images, drafts })}`;
			} else {
				payload = parsed.referenceDate
					? `v3\n${JSON.stringify({ text: parsed.text, history: parsed.history ?? [], referenceDate: parsed.referenceDate })}`
					: parsed.history
						? `v2\n${JSON.stringify({ text: parsed.text, history: parsed.history })}`
						: `v1\n${parsed.text}`;
			}
			const hash = createHash('sha256').update(payload).digest('hex');
			assert.equal(hash, item.hash, item.name);
			if (item.name.startsWith('client-computed-')) {
				const previous = clientDraftHashes.get(parsed.action);
				if (previous) {
					assert.equal(hash, previous, item.name);
				}
				clientDraftHashes.set(parsed.action, hash);
			}
		}
	}
}
for (const text of cases.jsonInvalidV3) {
	assert.throws(() => loadJsonV3(text));
}
assert.deepEqual(loadJsonV3('{"a":[{},[],{"x":1}],"b":"é"}'), { a: [{}, [], { x: 1 }], b: 'é' });
for (const number of [NaN, Infinity, -Infinity]) {
	const draft = structuredClone(
		cases.v3.find((item) => item.kind === 'draft' && !item.invalid).raw
	);
	draft.note.confidence = number;
	assert.throws(() => parseDraftV3(draft));
	draft.note.confidence = null;
	draft.amount.value = number;
	assert.throws(() => parseDraftV3(draft));
}
console.log(
	`V3 Python/browser contract parity: ${cases.v3.length} acceptance/rejection vectors and v4 hashes passed`
);

for (const item of cases.uploads) {
	if (item.invalid) {
		assert.throws(() => parseUploadRequest(item.raw));
	} else {
		assert.deepEqual(parseUploadRequest(item.raw), item.parsed);
	}
}
console.log(`Upload request parity: ${cases.uploads.length} cases passed`);

// Optional option metadata remains strict and survives both text and image history parsing.
const optionsQuestion = {
	status: 'needs_input',
	requestId: id,
	questionId: id,
	question: '付款人？\n1. 合成甲',
	options: [{ id: 'member-0', label: '合成甲' }],
	allowFreeText: false,
	purpose: 'payer',
	issues: [{ field: 'payerId', code: 'unknown_member' }]
};
assert.deepEqual(parseResponse(optionsQuestion), optionsQuestion);
assert.deepEqual(parseResponseV3(optionsQuestion), optionsQuestion);
const answer = {
	question: optionsQuestion.question,
	answer: '合成甲',
	questionId: id,
	optionId: 'member-0'
};
assert.deepEqual(
	parseRequestV3({
		action: 'analyze',
		requestId: id,
		images: ['uploads/synthetic/image.png'],
		history: [answer],
		conversationStartedAt: '2026-11-26T03:00:00Z'
	}).history,
	[answer]
);
for (const patch of [
	{ options: [] },

	{ options: [{ id: 'x', label: '甲'.repeat(81) }] },
	{ allowFreeText: 'false' }
]) {
	assert.throws(() => parseResponseV3({ ...optionsQuestion, ...patch }));
}

const resumeToken = 'v1.test.A_-0.sig';
const legacy = { requestId: id, text: '午餐', history: [answer], resumeToken };
const analyze = { ...legacy, action: 'analyze', conversationStartedAt: '2026-11-26T03:00:00Z' };
const options = Array.from({ length: 101 }, (_, i) => ({ id: String(i), label: '成員' + i }));
const vectors = [
	['parse_response_v3', { ...optionsQuestion, resumeToken, reply: '可繼續補充資料。' }, true],
	...['', '  ', null, false, '字'.repeat(501)].map((reply) => [
		'parse_response_v3',
		{ ...optionsQuestion, reply },
		false
	]),
	['parse_response_v3', { ...optionsQuestion, options: options.slice(0, 100) }, true],
	['parse_response_v3', { ...optionsQuestion, options }, false],
	[
		'parse_response_v3',
		{ status: 'rejected', requestId: id, issues: optionsQuestion.issues, resumeToken },
		false
	],
	['parse_request', { ...legacy, history: [] }, false],
	['parse_request_v3', { ...analyze, history: [] }, false],
	['parse_request_v3', { ...analyze, images: ['uploads/synthetic/image.png'] }, false]
];
for (const token of [resumeToken, 'x'.repeat(4096), '', 'x'.repeat(4097), 'x=', 'x\n', null, 1]) {
	const valid = token === resumeToken || token === 'x'.repeat(4096);
	for (const [name, body] of [
		['parse_request', legacy],
		['parse_request_v3', analyze],
		['parse_response_v3', optionsQuestion]
	]) {
		vectors.push([name, { ...body, resumeToken: token }, valid]);
	}
}
const results = JSON.parse(
	execFileSync(
		python,
		[
			'-c',
			`
import json, sys
from semantic_entry import contracts
results = []
for name, raw, _ in json.load(sys.stdin):
    try:
        results.append(getattr(contracts, name)(raw))
    except ValueError:
        results.append(None)
print(json.dumps(results))
`
		],
		{ cwd: service, input: JSON.stringify(vectors), encoding: 'utf8' }
	)
);
for (const [i, [name, raw, valid]] of vectors.entries()) {
	const parse = {
		parse_request: parseRequest,
		parse_request_v3: parseRequestV3,
		parse_response_v3: parseResponseV3
	}[name];
	if (valid) {
		assert.deepEqual(parse(raw), results[i]);
		assert.equal(results[i].resumeToken, raw.resumeToken);
	} else {
		assert.equal(results[i], null);
		assert.throws(() => parse(raw));
	}
}
console.log(`Python/browser options and resume parity: ${vectors.length} vectors passed`);

// Base bundles omit all option metadata; the new parser keeps accepting that wire shape.
const baseQuestion = {
	status: 'needs_input',
	requestId: id,
	question: '付款人？\n1. 甲\n2. 乙',
	issues: [{ field: 'payerId', code: 'unknown_member' }]
};
assert.deepEqual(parseResponse(baseQuestion), baseQuestion);
assert.deepEqual(parseResponseV3(baseQuestion), baseQuestion);
const baseHistory = [{ question: baseQuestion.question, answer: '2' }];
assert.deepEqual(
	parseRequest({ requestId: id, text: '午餐', history: baseHistory }).history,
	baseHistory
);
assert.deepEqual(
	parseRequestV3({
		action: 'analyze',
		requestId: id,
		text: '午餐',
		history: baseHistory,
		conversationStartedAt: '2026-11-26T03:00:00Z'
	}).history,
	baseHistory
);

for (const body of cases.readUrls) {
	assert.deepEqual(parseReadImageResponse(body, body.images.length), body);
	assert.throws(() => parseReadImageResponse(body, body.images.length + 1));
}
const readTarget = cases.readUrls[0].images[0];
for (const raw of [
	{},
	{ images: [] },
	{ images: [readTarget], extra: true },
	...[
		{ ...readTarget, extra: true },
		{ ...readTarget, path: 'uploads/a/../b.jpg' },
		{ ...readTarget, path: 'uploads/a/sub/a.jpg' },
		{ ...readTarget, url: 'http://read.example.test/a.jpg' },
		{ ...readTarget, url: 'invalid' },
		{ ...readTarget, expiresAt: 'invalid' },
		{ ...readTarget, path: null },
		{ path: readTarget.path, url: readTarget.url }
	].map((target) => ({ images: [target] }))
]) {
	assert.throws(() => parseReadImageResponse(raw, 1));
}
assert.throws(() => parseReadImageResponse({ images: [readTarget, readTarget] }, 2));
assert.throws(() => parseReadImageResponse({ images: Array(5).fill(readTarget) }, 5));
console.log(
	`Signed read URL response parity: ${cases.readUrls.length} Python outputs and invalid responses passed`
);
