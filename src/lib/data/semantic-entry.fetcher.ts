// Method B treats a POST as uncertain only after receiving persisting. A lost event can
// look unwritten: retrying the same requestId is protected by server idempotency,
// but changing the content and requestId can create a duplicate.
import { env } from '$env/dynamic/public';
import { supabase } from '$lib/supabase/supabaseClient';
import {
	SEMANTIC_TIMEOUT_MS,
	SEMANTIC_IMAGE_TIMEOUT_MS
} from '$lib/components/semantic-entry/timeouts';
export { SEMANTIC_TIMEOUT_MS, SEMANTIC_IMAGE_TIMEOUT_MS };
import {
	parseRequestV3,
	parseResponseV3,
	parseStatusResponseV3,
	parseStreamEventV3,
	MAX_REQUEST_BYTES_V3,
	parseUploadRequest,
	parseUploadResponse,
	parseReadImageResponse,
	type ReadImageTarget,
	type UploadRequest,
	type UploadTarget,
	type DraftFieldName,
	type ExpenseRow,
	type ScheduledExpenseRow,
	type SemanticRequestV3,
	type SemanticResponseV3
} from '@jopie/semantic-entry-contract';
export type SemanticAnalysisDelta = { requestId: string; seq: number; text: string };
export class SemanticEntryError extends Error {
	constructor(
		public code: string,
		public uncertain: boolean,
		public persisting: boolean = false
	) {
		super(code);
	}
}
type TraceContext = { conversationId?: string; sourceRequestId?: string };
const traceUuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
function traceHeaders(trace?: TraceContext): Record<string, string> {
	if (!trace?.conversationId || !traceUuid.test(trace.conversationId)) {
		return {};
	}
	return {
		'X-Semantic-Conversation': trace.conversationId,
		...(trace.sourceRequestId && traceUuid.test(trace.sourceRequestId)
			? { 'X-Semantic-Source': trace.sourceRequestId }
			: {})
	};
}

type Feedback =
	| {
			rating: 'up' | 'down';
			path: 'direct' | 'draft';
			input?: 'text' | 'image';
			draftCount?: number;
	  }
	| { drafts: { draftIndex: number; edited: boolean; editedFields: DraftFieldName[] }[] };
export async function sendFeedback(id: string, feedback: Feedback) {
	if (!traceUuid.test(id)) {
		return;
	}
	try {
		await call('/' + id + '/feedback', 'POST', feedback);
	} catch {
		// Best effort only. Never change the bookkeeping outcome.
	}
}

async function call(
	path: string,
	method: 'GET' | 'POST',
	body?: Feedback | SemanticRequestV3 | UploadRequest | { paths: string[] },
	signal?: AbortSignal,
	trace?: TraceContext,
	onPersisting?: () => void,
	onAnalysis?: (delta: SemanticAnalysisDelta) => void,
	onCorrection?: (correction: { requestId: string; text: string }) => void
): Promise<unknown> {
	const base = env.PUBLIC_SEMANTIC_ENTRY_URL;
	if (!base) {
		throw new SemanticEntryError('configuration', false);
	}
	let url: URL;
	try {
		url = new URL(`/semantic-entry${path}`, base);
		if (url.protocol !== 'https:' && !['localhost', '127.0.0.1'].includes(url.hostname)) {
			throw new Error('Invalid endpoint');
		}
	} catch {
		throw new SemanticEntryError('configuration', false);
	}
	const { data, error } = await supabase.auth.getSession();
	if (error || !data.session?.access_token) {
		throw new SemanticEntryError('unauthorized', false);
	}
	let writing = false;
	const isSubmission = method === 'POST' && path === '';
	try {
		signal?.throwIfAborted();
		const payload = body ? JSON.stringify(body) : undefined;
		if (payload && new TextEncoder().encode(payload).length > MAX_REQUEST_BYTES_V3) {
			throw new SemanticEntryError('invalid_request', false, writing);
		}
		const response = await fetch(url, {
			method,
			headers: {
				...traceHeaders(trace),
				Authorization: `Bearer ${data.session.access_token}`,
				...(body
					? {
							'Content-Type': 'application/json',
							Accept:
								path.startsWith('/uploads') || path.endsWith('/feedback')
									? 'application/json'
									: 'text/event-stream; semantic-version=3'
						}
					: { Accept: 'application/json; semantic-version=3' })
			},
			...(payload ? { body: payload } : {}),
			signal: AbortSignal.any([
				signal ?? new AbortController().signal,
				AbortSignal.timeout(
					path === '/uploads/urls'
						? 10000
						: body && 'action' in body && body.action === 'analyze' && body.images
							? SEMANTIC_IMAGE_TIMEOUT_MS
							: SEMANTIC_TIMEOUT_MS
				)
			])
		});
		if (path.endsWith('/feedback')) {
			return;
		}
		if (
			body &&
			'requestId' in body &&
			response.ok &&
			response.headers.get('Content-Type')?.includes('text/event-stream')
		) {
			if (!response.body) {
				throw new SemanticEntryError('invalid_response', writing, writing);
			}
			const reader = response.body.getReader();
			const decoder = new TextDecoder('utf-8', { fatal: true });
			function decode(value?: Uint8Array, stream = false) {
				try {
					return decoder.decode(value, { stream });
				} catch {
					throw new SemanticEntryError('invalid_response', writing, writing);
				}
			}
			let buffer = '';
			let size = 0;
			let nextSeq = 0;
			let analysisCodePoints = 0;
			let corrected = false;
			let terminalResult: SemanticResponseV3 | undefined;
			try {
				for (;;) {
					const { value, done } = await reader.read();
					if (done) {
						buffer += decode();
						if (terminalResult && !buffer.trim()) {
							return terminalResult;
						}
						throw new SemanticEntryError('invalid_response', writing, writing);
					}
					size += value.length;
					if (size > 65536) {
						throw new SemanticEntryError('invalid_response', writing, writing);
					}
					buffer += decode(value, true);
					// SSE accepts LF and CRLF; preserve CR at chunk boundaries.
					let boundary: RegExpExecArray | null;
					while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
						const frame = buffer.slice(0, boundary.index);
						buffer = buffer.slice(boundary.index + boundary[0].length);
						let name = '';
						const data: string[] = [];
						for (const line of frame.split(/\r?\n/)) {
							if (line.startsWith('event:')) {
								name = line.slice(6).trim();
							} else if (line.startsWith('data:')) {
								data.push(line.slice(5).replace(/^ /, ''));
							}
						}
						if (!data.length) {
							continue;
						}
						if (terminalResult) {
							throw new SemanticEntryError('invalid_response', writing, writing);
						}
						let event;
						try {
							event = parseStreamEventV3(name, JSON.parse(data.join('\n')));
						} catch {
							throw new SemanticEntryError('invalid_response', writing, writing);
						}
						if (event.type === 'error') {
							throw new SemanticEntryError(event.code, writing, writing);
						}
						const id =
							event.type === 'result' ? event.result.requestId : event.requestId;
						if (id !== body.requestId) {
							throw new SemanticEntryError('invalid_response', writing, writing);
						}
						if (event.type === 'analysis_delta') {
							analysisCodePoints += [...event.text].length;
							if (writing || event.seq !== nextSeq || analysisCodePoints > 200) {
								throw new SemanticEntryError('invalid_response', writing, writing);
							}
							nextSeq++;
							onAnalysis?.(event);
							continue;
						}
						if (event.type === 'analysis_correction') {
							if (writing || corrected) {
								throw new SemanticEntryError('invalid_response', writing, writing);
							}
							corrected = true;
							onCorrection?.({ requestId: event.requestId, text: event.text });
							continue;
						}
						if (event.type === 'persisting') {
							if (writing) {
								throw new SemanticEntryError('invalid_response', writing, writing);
							}
							writing = true;
							onPersisting?.();
						} else {
							if (
								writing &&
								event.result.status !== 'created' &&
								event.result.status !== 'scheduled_created'
							) {
								throw new SemanticEntryError('invalid_response', writing, writing);
							}
							terminalResult = event.result;
						}
					}
				}
			} finally {
				await reader.cancel().catch(() => {});
				reader.releaseLock();
			}
		}
		const result = await response.json().catch(() => {
			throw new SemanticEntryError(
				'invalid_response',
				isSubmission ? writing : !path.startsWith('/uploads'),
				writing
			);
		});
		if (!response.ok && (path.startsWith('/uploads') || response.status !== 422)) {
			throw new SemanticEntryError(
				typeof result?.error?.code === 'string' ? result.error.code : 'service_error',
				isSubmission
					? writing
					: path.startsWith('/uploads')
						? false
						: typeof result?.error?.uncertain === 'boolean'
							? result.error.uncertain
							: response.status >= 500,
				writing
			);
		}
		return result;
	} catch (error) {
		if (error instanceof SemanticEntryError) {
			throw error;
		}
		throw new SemanticEntryError(
			'connection',
			isSubmission ? writing : !path.startsWith('/uploads'),
			writing
		);
	}
}
export async function submitSemanticEntry(
	request: SemanticRequestV3,
	signal?: AbortSignal,
	onPersisting?: () => void,
	onAnalysis?: (delta: SemanticAnalysisDelta) => void,
	onCorrection?: (correction: { requestId: string; text: string }) => void,
	trace?: TraceContext
): Promise<SemanticResponseV3> {
	let parsed: SemanticRequestV3;
	try {
		parsed = parseRequestV3(request);
	} catch {
		throw new SemanticEntryError('invalid_request', false);
	}
	let persisting = false;
	const result = await call(
		'',
		'POST',
		parsed,
		signal,
		trace,
		() => {
			persisting = true;
			onPersisting?.();
		},
		onAnalysis,
		onCorrection
	);
	try {
		const response = parseResponseV3(result);
		if (response.requestId !== parsed.requestId) {
			throw new Error('Request mismatch');
		}
		return response;
	} catch {
		throw new SemanticEntryError('invalid_response', persisting, persisting);
	}
}
export type CompletedStatusResult =
	| { expenses: ExpenseRow[]; replayed: true }
	| { scheduledExpense: ScheduledExpenseRow; replayed: true };

export async function getSemanticEntryStatus(
	requestId: string,
	signal?: AbortSignal,
	trace?: TraceContext
): Promise<CompletedStatusResult | null> {
	const result = await call(`/${encodeURIComponent(requestId)}`, 'GET', undefined, signal, trace);
	try {
		const response = parseStatusResponseV3(result);
		if (response.requestId !== requestId) {
			throw new Error('Request mismatch');
		}
		if (response.status === 'not_found') {
			return null;
		}
		return 'scheduledExpense' in response
			? { scheduledExpense: response.scheduledExpense, replayed: true }
			: { expenses: response.expenses, replayed: true };
	} catch {
		throw new SemanticEntryError('invalid_response', true);
	}
}

export async function requestImageUploads(
	files: UploadRequest['files'],
	signal?: AbortSignal
): Promise<UploadTarget[]> {
	let request: UploadRequest;
	try {
		request = parseUploadRequest({ files });
	} catch {
		throw new SemanticEntryError('invalid_request', false);
	}
	const result = await call('/uploads', 'POST', request, signal);
	try {
		return parseUploadResponse(result, files.length).uploads;
	} catch {
		throw new SemanticEntryError('invalid_response', false);
	}
}
export async function uploadImage(
	target: UploadTarget,
	file: Blob,
	signal?: AbortSignal
): Promise<void> {
	try {
		const response = await fetch(target.url, {
			method: 'PUT',
			headers: target.requiredHeaders,
			body: file,
			signal: AbortSignal.any([
				signal ?? new AbortController().signal,
				AbortSignal.timeout(60000)
			])
		});
		if (!response.ok) {
			throw new Error('Upload failed');
		}
	} catch {
		throw new SemanticEntryError('image_upload', false);
	}
}

export async function requestImageUrls(
	paths: string[],
	signal?: AbortSignal
): Promise<ReadImageTarget[]> {
	if (
		paths.length < 1 ||
		paths.length > 4 ||
		new Set(paths).size !== paths.length ||
		paths.some(
			(path) =>
				!/^uploads\/[^/]+\/[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/.test(path) ||
				path.includes('..')
		)
	) {
		throw new SemanticEntryError('invalid_request', false);
	}
	const result = await call('/uploads/urls', 'POST', { paths }, signal);
	try {
		const images = parseReadImageResponse(result, paths.length).images;
		if (images.some((image, index) => image.path !== paths[index])) {
			throw new Error('Path mismatch');
		}
		return images;
	} catch {
		throw new SemanticEntryError('invalid_response', false);
	}
}

// One missing object rejects a whole batch; recover its surviving paths individually.
export async function restoredImageUrls(
	paths: string[],
	signal?: AbortSignal
): Promise<Map<string, ReadImageTarget>> {
	const unique = [...new Set(paths.filter(Boolean))];
	const batches: string[][] = [];
	for (let i = 0; i < unique.length; i += 4) {
		batches.push(unique.slice(i, i + 4));
	}
	const images = await Promise.all(
		batches.map(async (batch) => {
			try {
				return await requestImageUrls(batch, signal);
			} catch (error) {
				if (
					!(error instanceof SemanticEntryError) ||
					error.code !== 'image_not_found' ||
					batch.length === 1 ||
					signal?.aborted
				) {
					return [];
				}
				const results = await Promise.allSettled(
					batch.map((path) => requestImageUrls([path], signal))
				);
				return results.flatMap((result) =>
					result.status === 'fulfilled' ? result.value : []
				);
			}
		})
	);
	return new Map(images.flat().map((image) => [image.path, image]));
}
