import type { ExpenseScope, ShareEntry } from './expense';
export type ExpenseDraftStatus = 'pending' | 'approved' | 'rejected';
export interface ApproveDraftExpenseInput {
	note: string;
	amount: number;
	currency: 'TWD';
	ts: string;
	payer_email: string;
	scope: ExpenseScope;
	shares_json: ShareEntry;
	category_id: string;
}
export interface ExpenseDraftRow extends ApproveDraftExpenseInput {
	id: string;
	created_by: string;
	created_by_email: string;
	source_client_id: string;
	idempotency_key: string;
	input_hash: string;
	status: ExpenseDraftStatus;
	original_payload: unknown;
	request_fingerprint: unknown;
	possible_duplicate: boolean;
	reviewed_by_email: string | null;
	reviewed_at: string | null;
	reject_reason: string | null;
	approved_expense_id: string | null;
	created_at: string;
	updated_at: string;
	expires_at: string;
}
