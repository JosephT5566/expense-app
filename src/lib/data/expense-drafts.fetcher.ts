import { supabase } from '$lib/supabase/supabaseClient';
import type { ExpenseDraftRow, ApproveDraftExpenseInput } from '$lib/types/expense-draft';

export async function fetchPendingExpenseDrafts(): Promise<ExpenseDraftRow[]> {
	const { data, error } = await supabase
		.from('expense_drafts')
		.select('*')
		.eq('status', 'pending')
		.gt('expires_at', new Date().toISOString())
		.order('created_at', { ascending: false });
	if (error) {
		throw error;
	}
	return data;
}
export async function fetchProcessedExpenseDrafts(limit = 50): Promise<ExpenseDraftRow[]> {
	const { data, error } = await supabase
		.from('expense_drafts')
		.select('*')
		.in('status', ['approved', 'rejected'])
		.order('reviewed_at', { ascending: false, nullsFirst: false })
		.order('updated_at', { ascending: false })
		.limit(limit);
	if (error) {
		throw error;
	}
	return data;
}
export async function approveExpenseDraft(
	draftId: string,
	expense?: ApproveDraftExpenseInput
): Promise<ExpenseDraftRow> {
	const { data, error } = await supabase.rpc('approve_expense_draft', {
		p_draft_id: draftId,
		...(expense ? { p_expense: expense } : {})
	});
	if (error) {
		throw error;
	}
	return data;
}
export async function rejectExpenseDraft(
	draftId: string,
	reason?: string | null
): Promise<ExpenseDraftRow> {
	const { data, error } = await supabase.rpc('reject_expense_draft', {
		p_draft_id: draftId,
		p_reason: reason?.trim() || null
	});
	if (error) {
		throw error;
	}
	return data;
}

const messages: Record<string, string> = {
	draft_already_rejected: '此草稿已被拒絕，無法通過。',
	draft_already_approved: '此草稿已通過入帳，無法拒絕。',
	draft_expired: '此草稿已超過 30 天有效期，無法審核。',
	draft_not_found: '找不到此草稿，或沒有權限審核。',
	'Draft scope cannot change': '審核時無法變更個人／家庭類型。',
	web_session_required: '請使用網頁登入帳號進行審核。',
	'Invalid expense date': '日期無效，不能是未來日期。',
	'Invalid amount': '金額必須為正整數。',
	'Invalid category': '分類無效，請重新選擇。',
	'Invalid expense split': '分攤設定無效，家庭支出需至少兩人且分攤總和須等於金額。',
	'Invalid expense values': '支出欄位格式不正確，請檢查後重試。'
};
messages['Invalid share'] = messages['Invalid expense split'];
messages['Invalid expense fields'] = messages['Invalid expense values'];
export function formatDraftRpcError(error: unknown) {
	const e = error as { message?: unknown; code?: unknown } | null;
	const key = Object.keys(messages).find((k) =>
		[error, e?.message, e?.code].some((v) => typeof v === 'string' && v.includes(k))
	);
	return key ? messages[key] : '審核操作失敗，請稍後再試。';
}
