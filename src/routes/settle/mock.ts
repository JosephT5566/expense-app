import type { ExpenseRow } from '$lib/types/expense';

export const mockdata: ExpenseRow[] = [
	{
		id: 'fba857f3-50d5-4702-9239-77338ef5155f',
		ts: '2025-10-10T18:07:46.644419+00:00',
		payer_email: 'zxp930110gg@gmail.com',
		amount: 30,
		currency: 'TWD',
		category_id: '92bbede9-5479-4b88-9bf8-84200dddc326',
		note: 'test1011',
		shares_json: {
			'zxp930110gg@gmail.com': 10,
			'lionheart0721@gmail.com': 20
		},
		meta: '',
		created_at: '2025-10-10T18:07:46.644419+00:00',
		updated_at: '2025-10-10T18:07:46.644419+00:00',
		scope: 'household',
		is_settled: false
	},
	{
		id: 'e4ff948d-c003-41c4-8e8d-d1d4eab73b54',
		ts: '2025-10-10T18:05:52.071184+00:00',
		payer_email: 'zxp930110gg@gmail.com',
		amount: 100,
		currency: 'TWD',
		category_id: 'b32edcd1-2670-46e6-b6ca-d41d0e5537d4',
		note: 'test',
		shares_json: {
			'zxp930110gg@gmail.com': 100
		},
		meta: '',
		created_at: '2025-10-10T18:05:52.071184+00:00',
		updated_at: '2025-10-10T18:05:52.071184+00:00',
		scope: 'personal',
		is_settled: true
	},
	{
		id: '12af8f11-5edd-46e8-8eac-ffa891e42c0a',
		ts: '2025-10-07T02:54:46.055433+00:00',
		payer_email: 'zxp930110gg@gmail.com',
		amount: 150,
		currency: 'TWD',
		category_id: 'b32edcd1-2670-46e6-b6ca-d41d0e5537d4',
		note: '個人日用品-刮鬍刀',
		shares_json: {
			'zxp930110gg@gmail.com': 150
		},
		meta: '',
		created_at: '2025-10-07T08:54:46.055433+00:00',
		updated_at: '2025-10-12T04:06:18.874595+00:00',
		scope: 'personal',
		is_settled: true
	},
	{
		id: '8d261802-91f6-443c-abc8-55945cab3c7d',
		ts: '2025-10-06T08:54:46.055433+00:00',
		payer_email: 'lionheart0721@gmail.com',
		amount: 65,
		currency: 'TWD',
		category_id: 'd7af609c-cebf-4083-b0ba-ca021e9b6814',
		note: '個人飲料-紅茶',
		shares_json: {
			'lionheart0721@gmail.com': 65
		},
		meta: '',
		created_at: '2025-10-07T08:54:46.055433+00:00',
		updated_at: '2025-10-07T08:58:41.728007+00:00',
		scope: 'personal',
		is_settled: false
	},
	{
		id: '2fdbb094-2036-4ab9-a819-f6807ab7bc05',
		ts: '2025-10-06T07:36:04.005269+00:00',
		payer_email: 'zxp930110gg@gmail.com',
		amount: 4400,
		currency: 'TWD',
		category_id: 'd3a247fe-f89b-4e0d-b51b-b669046965f8',
		note: '台中一日遊',
		shares_json: {
			'zxp930110gg@gmail.com': 2300,
			'lionheart0721@gmail.com': 2100
		},
		meta: '',
		created_at: '2025-10-07T07:36:04.005269+00:00',
		updated_at: '2025-10-12T04:07:12.622718+00:00',
		scope: 'household',
		is_settled: false
	},
	{
		id: '0e108d26-543a-428c-9d84-7a0c898eb689',
		ts: '2025-10-05T08:54:46.055433+00:00',
		payer_email: 'zxp930110gg@gmail.com',
		amount: 75,
		currency: 'TWD',
		category_id: 'b32edcd1-2670-46e6-b6ca-d41d0e5537d4',
		note: '個人早餐-蛋餅',
		shares_json: {
			'zxp930110gg@gmail.com': 75
		},
		meta: '',
		created_at: '2025-10-07T08:54:46.055433+00:00',
		updated_at: '2025-10-07T08:57:55.546024+00:00',
		scope: 'personal',
		is_settled: false
	},
	{
		id: '13825997-7d12-4c86-b5c0-60440b986557',
		ts: '2025-10-05T07:36:04.005269+00:00',
		payer_email: 'lionheart0721@gmail.com',
		amount: 340,
		currency: 'TWD',
		category_id: '5508055e-28ba-47cd-a68a-875360363080',
		note: '家樂福衛生紙、洗衣精',
		shares_json: {
			'zxp930110gg@gmail.com': 170,
			'lionheart0721@gmail.com': 170
		},
		meta: '',
		created_at: '2025-10-07T07:36:04.005269+00:00',
		updated_at: '2025-10-07T08:54:46.055433+00:00',
		scope: 'household',
		is_settled: false
	},
	{
		id: 'e8d92c98-0515-4dbe-aefa-79025ba04c8b',
		ts: '2025-10-04T07:36:04.005269+00:00',
		payer_email: 'lionheart0721@gmail.com',
		amount: 140,
		currency: 'TWD',
		category_id: 'd7af609c-cebf-4083-b0ba-ca021e9b6814',
		note: '珍煮丹奶茶',
		shares_json: {
			'zxp930110gg@gmail.com': 70,
			'lionheart0721@gmail.com': 70
		},
		meta: '',
		created_at: '2025-10-07T07:36:04.005269+00:00',
		updated_at: '2025-10-07T08:54:46.055433+00:00',
		scope: 'household',
		is_settled: false
	},
	{
		id: 'e43758e8-13ec-4d6d-b9a7-cc22dc6665e8',
		ts: '2025-10-02T07:36:04.005269+00:00',
		payer_email: 'zxp930110gg@gmail.com',
		amount: 800,
		currency: 'TWD',
		category_id: 'c962ebd4-3439-4eac-a465-b892392b6f40',
		note: '火鍋',
		shares_json: {
			'zxp930110gg@gmail.com': 400,
			'lionheart0721@gmail.com': 400
		},
		meta: '',
		created_at: '2025-10-07T07:36:04.005269+00:00',
		updated_at: '2025-10-07T08:54:46.055433+00:00',
		scope: 'household',
		is_settled: false
	},
	{
		id: 'ec38f332-629f-4f1c-a89a-4f99d6261255',
		ts: '2025-10-01T07:36:04.005269+00:00',
		payer_email: 'lionheart0721@gmail.com',
		amount: 500,
		currency: 'TWD',
		category_id: 'a8e0bb28-7c4b-4242-9ee2-bf138f9e64ad',
		note: '朋友生日禮物',
		shares_json: {
			'zxp930110gg@gmail.com': 250,
			'lionheart0721@gmail.com': 250
		},
		meta: '',
		created_at: '2025-10-07T07:36:04.005269+00:00',
		updated_at: '2025-10-07T08:54:46.055433+00:00',
		scope: 'household',
		is_settled: false
	}
];
