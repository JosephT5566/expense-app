-- Synthetic fixtures only. Run after the complete migration chain.
do $$ begin
  if current_database()<>'jopie_baseline_test' then
    raise exception 'Disposable jopie_baseline_test database required';
  end if;
end $$;
begin;
set local plpgsql.check_asserts = on;
insert into public.app_settings(allowed_emails) values(array['a@example.test','b@example.test']::citext[]);
insert into public.categories(id,name) values('11111111-1111-4111-8111-111111111111','Synthetic draft category');

create function pg_temp.expect_error(statement text, expected text, msg text default null)
returns void language plpgsql as $$
begin
  begin
    execute statement;
  exception when others then
    if sqlstate<>expected or (msg is not null and sqlerrm<>msg) then raise; end if;
    return;
  end;
  raise exception 'Expected % from %',expected,statement;
end $$;

set local role anon;
do $$ begin
  perform set_config('request.jwt.claims','{}',true);
  perform pg_temp.expect_error($q$select validate_draft_expense('{}')$q$,'42501');
  perform pg_temp.expect_error('select lock_review_draft(gen_random_uuid())','42501');
  perform pg_temp.expect_error('select * from expense_drafts','42501');
  perform pg_temp.expect_error($q$select create_expense_draft('k','h','{}','{}')$q$,'42501');
  perform pg_temp.expect_error('select approve_expense_draft(gen_random_uuid())','42501');
  perform pg_temp.expect_error('select reject_expense_draft(gen_random_uuid())','42501');
end $$;
reset role;
set local role authenticated;
do $$
declare
  web jsonb := '{"sub":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","email":"a@example.test"}';
  client jsonb := web || '{"client_id":"app"}'::jsonb;
  other_user jsonb := '{"sub":"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb","email":"b@example.test"}';
  cat uuid := '11111111-1111-4111-8111-111111111111';
  midnight timestamptz := date_trunc('day',now(),'Asia/Taipei');
  p jsonb := jsonb_build_object('note','Synthetic','amount',100,'currency','TWD',
    'ts',midnight,'payer_email','a@example.test','scope','personal','category_id',cat,
    'shares_json','{"a@example.test":100}'::jsonb,'is_settled',true);
  h jsonb := p || '{"scope":"household","shares_json":{"a@example.test":60,"b@example.test":40},"is_settled":false,"note":"Shared"}'::jsonb;
  schedule jsonb := (p-'ts'-'is_settled') || jsonb_build_object('kind','one_time',
    'scheduled_for',midnight+interval '24 hours','recurrence_rule',null,
    'recurrence_weekday',null,'recurrence_month_day',null);
  inserts text[] := array[
    $q$insert into categories(name) values('Temporary')$q$,
    $q$insert into expenses(payer_email,amount,scope,shares_json,note)
       values('a@example.test',1,'personal','{"a@example.test":1}','Temporary')$q$,
    $q$insert into scheduled_expenses(owner_email,payer_email,note,amount,scheduled_for,scope)
       values('a@example.test','a@example.test','Temporary',1,now(),'personal')$q$
  ];
  writes text[] := array[
    'select consume_semantic_entry_quota()',
    $q$select fn_insert_expense(now(),'a@example.test',1,'TWD',null,'Web','{"a@example.test":1}')$q$,
    $q$select fn_mark_settled_ids('a@example.test',array(select id from expenses))$q$,
    $q$select fn_mark_settled_range('a@example.test',now()-interval '1 day',now()+interval '1 day')$q$,
    $q$select fn_toggle_settled_ids('a@example.test',array(select id from expenses))$q$,
    format('select create_semantic_expense(gen_random_uuid(),repeat(''a'',64),%L)',p),
    format('select create_semantic_expenses(gen_random_uuid(),repeat(''b'',64),%L)',jsonb_build_array(h)),
    format('select create_semantic_scheduled_expense(gen_random_uuid(),repeat(''c'',64),%L)',schedule)
  ];
  stmt text;
  tbl text;
  n integer;
  first_row jsonb;
  replay jsonb;
  personal uuid;
  shared uuid;
  refused uuid;
  reviewed expense_drafts;
  posted uuid;
  invalid jsonb;
begin
  perform set_config('request.jwt.claims',web::text,true);
  perform pg_temp.expect_error(format('select create_expense_draft(''p'',''hash'',%L,''{}'')',p),'42501');
  perform pg_temp.expect_error($q$select validate_draft_expense('{}')$q$,'42501');
  perform pg_temp.expect_error('select lock_review_draft(gen_random_uuid())','42501');
  assert not is_oauth_client_token();
  assert consume_semantic_entry_quota();
  foreach stmt in array array['insert into expense_drafts default values',
    'update expense_drafts set status=''approved''','delete from expense_drafts'] loop
    perform pg_temp.expect_error(stmt,'42501');
  end loop;
  foreach stmt in array inserts loop execute stmt; end loop;
  perform set_config('request.jwt.claims',client::text,true);
  foreach stmt in array inserts loop perform pg_temp.expect_error(stmt,'42501'); end loop;
  foreach stmt in array writes loop
    perform pg_temp.expect_error(stmt,'42501','oauth_client_write_forbidden');
  end loop;
  foreach tbl in array array['categories','expenses','scheduled_expenses'] loop
    execute format('select count(*) from %I',tbl) into n;
    assert n>0, 'OAuth SELECT lost';
    execute format('update %I set id=id',tbl);
    get diagnostics n=row_count;
    assert n=0, 'OAuth UPDATE allowed';
    execute format('delete from %I',tbl);
    get diagnostics n=row_count;
    assert n=0, 'OAuth DELETE allowed';
  end loop;
  perform set_config('request.jwt.claims',web::text,true);
  foreach tbl in array array['categories','expenses','scheduled_expenses'] loop
    execute format('update %I set id=id',tbl);
    get diagnostics n=row_count;
    assert n>0, 'Web UPDATE denied';
    execute format('delete from %I where %I=''Temporary''',tbl,case when tbl='categories' then 'name' else 'note' end);
    get diagnostics n=row_count;
    assert n=1, 'Web DELETE denied';
  end loop;
  assert not exists(select from expenses);
  perform set_config('request.jwt.claims',client::text,true);
  foreach stmt in array array['insert into expense_drafts default values',
    'update expense_drafts set status=''approved''','delete from expense_drafts'] loop
    perform pg_temp.expect_error(stmt,'42501');
  end loop;
  foreach invalid in array array[
    '{"note":" "}'::jsonb,'{"amount":0}','{"amount":100.001}','{"currency":"USD"}',
    '{"category_id":"00000000-0000-0000-0000-000000000000"}',
    '{"payer_email":"b@example.test","shares_json":{"b@example.test":100}}',
    '{"scope":"household","is_settled":false}',
    '{"shares_json":{"a@example.test":99}}',
    '{"scope":"household","is_settled":false,"shares_json":{"a@example.test":101,"b@example.test":-1}}',
    '{"scope":"household","is_settled":false,"shares_json":{"a@example.test":99,"x@example.test":1}}',
    jsonb_build_object('ts',midnight+interval '24 hours')
  ] loop
    perform pg_temp.expect_error(format('select create_expense_draft(''bad'',''h'',%L,''{}'')',p||invalid),'PT422');
  end loop;
  perform pg_temp.expect_error(format('select create_expense_draft('' '',''hash'',%L,''{}'')',p),'PT400');
  perform pg_temp.expect_error(format('select create_expense_draft(''key'','''',%L,''{}'')',p),'PT400');
  perform pg_temp.expect_error(format('select create_expense_draft(repeat(''k'',201),''h'',%L,''{}'')',p),'PT400');
  foreach invalid in array array[null::jsonb,'null'::jsonb,'[]'::jsonb] loop
    perform pg_temp.expect_error(format('select create_expense_draft(''bad'',''h'',%L,%L)',p,invalid),
      'PT422','Original payload must be an object');
  end loop;
  first_row := create_expense_draft('p','hash',p,p);
  personal := (first_row->>'id')::uuid;
  assert first_row @> '{"status":"pending","source_client_id":"app","replayed":false,"possible_duplicate":false}';
  assert (first_row->>'created_by')::uuid=auth.uid();
  assert (first_row->>'expires_at')::timestamptz=now()+interval '30 days';
  replay := create_expense_draft('p','hash',p,p);
  assert replay=first_row || '{"replayed":true}'::jsonb;
  perform pg_temp.expect_error(format('select create_expense_draft(''p'',''different'',%L,''{}'')',p),'PT409','idempotency_conflict');
  perform pg_temp.expect_error(format('select create_expense_draft(''p'',''hash'',%L,%L)',
    p||'{"note":"Changed"}'::jsonb,p),'PT409','idempotency_conflict');
  assert create_expense_draft('p','hash',p||jsonb_build_object('ts',midnight-interval '24 hours'),p)
    @> '{"replayed":true}';
  shared := (create_expense_draft('h','hash',h,h)->>'id')::uuid;
  replay := create_expense_draft('second','hash',h,h);
  assert replay @> '{"possible_duplicate":true,"replayed":false}';
  assert create_expense_draft('second','hash',h,h) @> '{"possible_duplicate":true,"replayed":true}';
  foreach invalid in array array[client-'sub',web-'sub'] loop
    perform set_config('request.jwt.claims',invalid::text,true);
    perform pg_temp.expect_error(format('select create_expense_draft(''bad'',''h'',%L,%L)',p,p),'42501');
    perform pg_temp.expect_error(format('select approve_expense_draft(%L)',shared),'42501','web_session_required');
    perform pg_temp.expect_error(format('select reject_expense_draft(%L)',shared),'42501','web_session_required');
  end loop;
  foreach invalid in array array[web||'{"client_id":""}'::jsonb,web||'{"client_id":"   "}'::jsonb,
    web||'{"client_id":null}'::jsonb,web||'{"client_id":42}'::jsonb] loop
    begin
      perform set_config('request.jwt.claims',invalid::text,true);
      assert not is_oauth_client_token();
      perform pg_temp.expect_error(format('select create_expense_draft(''bad'',''h'',%L,%L)',p,p),'42501');
      foreach stmt in array inserts loop execute stmt; end loop;
      foreach tbl in array array['categories','expenses','scheduled_expenses'] loop
        execute format('update %I set id=id',tbl);
        get diagnostics n=row_count;
        assert n>0, 'Web UPDATE denied';
        execute format('delete from %I where %I=''Temporary''',tbl,case when tbl='categories' then 'name' else 'note' end);
        get diagnostics n=row_count;
        assert n=1, 'Web DELETE denied';
      end loop;
      foreach stmt in array writes loop execute stmt; end loop;
      perform approve_expense_draft(shared);
      perform reject_expense_draft(personal);
      -- Roll back this variant so every claim exercises the same pending rows.
      raise sqlstate 'ZX155';
    exception when sqlstate 'ZX155' then null;
    end;
  end loop;
  perform set_config('request.jwt.claims',web::text,true);
  perform pg_temp.expect_error(format('select approve_expense_draft(%L,%L)',personal,h),'PT422','Draft scope cannot change');
  perform pg_temp.expect_error(format('select approve_expense_draft(%L,%L)',shared,p),'PT422','Draft scope cannot change');
  perform set_config('request.jwt.claims',client::text,true);
  refused := (replay->>'id')::uuid;
  assert (select count(*) from expense_drafts)=3 and not exists(select from expenses);
  perform pg_temp.expect_error(format('select approve_expense_draft(%L)',shared),'42501');
  perform pg_temp.expect_error(format('select reject_expense_draft(%L)',shared),'42501');
  perform set_config('request.jwt.claims',(other_user||'{"email":"outside@example.test"}'::jsonb)::text,true);
  assert not exists(select from expense_drafts);
  perform pg_temp.expect_error(format('select approve_expense_draft(%L)',shared),'42501');
  perform set_config('request.jwt.claims',other_user::text,true);
  assert (select count(*) from expense_drafts)=2 and not exists(select from expense_drafts where id=personal);
  perform pg_temp.expect_error(format('select approve_expense_draft(%L)',personal),'42501');
  perform pg_temp.expect_error(format('select reject_expense_draft(%L)',personal),'42501');
  perform pg_temp.expect_error(format('select approve_expense_draft(%L,%L)',shared,h||'{"amount":99}'::jsonb),'PT422');
  assert not exists(select from expenses) and (select status from expense_drafts where id=shared)='pending';
  reviewed := approve_expense_draft(shared,h||'{"note":"Edited"}'::jsonb);
  posted := reviewed.approved_expense_id;
  assert reviewed.status='approved' and reviewed.original_payload=h and reviewed.note='Edited';
  assert reviewed.reviewed_by_email='b@example.test' and reviewed.reviewed_at=now();
  assert exists(select from expenses where id=posted and note='Edited' and not is_settled);
  assert (select count(*) from expense_shares where expense_id=posted)=2;
  reviewed := approve_expense_draft(shared);
  assert reviewed.approved_expense_id=posted and (select count(*) from expenses)=1;
  perform pg_temp.expect_error(format('select reject_expense_draft(%L)',shared),'P0001','draft_already_approved');
  reviewed := reject_expense_draft(refused,'  reason  ');
  assert reviewed.status='rejected' and reviewed.reject_reason='reason' and reviewed.reviewed_by_email='b@example.test';
  reviewed := reject_expense_draft(refused);
  assert reviewed.reject_reason='reason';
  perform pg_temp.expect_error(format('select approve_expense_draft(%L)',refused),'P0001','draft_already_rejected');
  perform set_config('request.jwt.claims',web::text,true);
  reviewed := approve_expense_draft(personal);
  assert exists(select from expenses where id=reviewed.approved_expense_id and is_settled);
  delete from expenses where id=posted;
  reviewed := approve_expense_draft(shared);
  assert reviewed.approved_expense_id=posted and (select count(*) from expenses)=1;
  perform set_config('request.jwt.claims',client::text,true);
  assert create_expense_draft('h','hash',h,h) @> '{"replayed":true,"note":"Edited"}';
  replay := create_expense_draft('posted','hash',p,p);
  assert replay @> '{"possible_duplicate":true}';
  perform set_config('request.jwt.claims',web::text,true);
  foreach stmt in array writes loop execute stmt; end loop;
  assert (select count(*) from expenses)=4 and (select count(*) from scheduled_expenses)=1;
end $$;

reset role;
update expense_drafts set expires_at=now(), note='Expired only' where idempotency_key='posted';
-- Move existing rows off today's Taipei date, then seed exactly 50 and 100.
update expense_drafts set created_at=date_trunc('day',now(),'Asia/Taipei')-interval '1 second';
set local role authenticated;
do $$
declare
  p jsonb;
  expired uuid;
begin
  perform set_config('request.jwt.claims','{"sub":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","email":"a@example.test"}',true);
  select id,original_payload into strict expired,p from expense_drafts where idempotency_key='posted';
  perform pg_temp.expect_error(format('select approve_expense_draft(%L)',expired),'P0001','draft_expired');
  perform pg_temp.expect_error(format('select reject_expense_draft(%L)',expired),'P0001','draft_expired');
  perform set_config('request.jwt.claims',(auth.jwt()||'{"client_id":"app"}'::jsonb)::text,true);
  assert create_expense_draft('daily1','hash',p||'{"note":"Expired only"}'::jsonb,p)
    @> '{"possible_duplicate":false}';
  for i in 2..50 loop
    perform create_expense_draft('daily'||i,'hash',p,p);
  end loop;
  assert create_expense_draft('daily2','hash',p,p) @> '{"replayed":true}';
  perform pg_temp.expect_error(format('select create_expense_draft(''51'',''hash'',%L,''{}'')',p),'PT429','daily_draft_limit_exceeded');
end $$;
reset role;
update expense_drafts set created_at=date_trunc('day',now(),'Asia/Taipei')-interval '1 second';
set local role authenticated;
do $$
declare
  p jsonb;
begin
  perform set_config('request.jwt.claims','{"sub":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","email":"a@example.test"}',true);
  select original_payload into strict p from expense_drafts where idempotency_key='posted';
  perform set_config('request.jwt.claims',(auth.jwt()||'{"client_id":"second"}'::jsonb)::text,true);
  for i in 1..50 loop
    perform create_expense_draft('daily'||i,'hash',p,p);
  end loop;
end $$;
reset role;
update expense_drafts set created_at=now()-interval '2 days';
set local role authenticated;
do $$
declare
  p jsonb;
  d expense_drafts;
begin
  perform set_config('request.jwt.claims','{"sub":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","email":"a@example.test","client_id":"second"}',true);
  select * into strict d from expense_drafts where idempotency_key='daily1' and source_client_id='second';
  p := d.original_payload;
  perform pg_temp.expect_error(format('select create_expense_draft(''101'',''hash'',%L,''{}'')',p),'PT429','pending_draft_limit_exceeded');
  perform set_config('request.jwt.claims',(auth.jwt()-'client_id')::text,true);
  d := reject_expense_draft(d.id);
  assert d.reject_reason is null;
  perform set_config('request.jwt.claims',(auth.jwt()||'{"client_id":"second"}'::jsonb)::text,true);
  d := jsonb_populate_record(null::expense_drafts, create_expense_draft('101','hash',p,p));
  assert d.status='pending' and d.idempotency_key='101';
  -- Free the slot again so later fixtures keep their pending counts.
  perform set_config('request.jwt.claims',(auth.jwt()-'client_id')::text,true);
  assert (reject_expense_draft(d.id)).status='rejected';
end $$;
-- Isolate duplicate visibility from the quota fixtures.
do $$
declare
  a jsonb := '{"sub":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","email":"a@example.test"}';
  b jsonb := '{"sub":"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb","email":"b@example.test"}';
  oauth jsonb := '{"client_id":"privacy"}';
  cat uuid := gen_random_uuid();
  p jsonb := jsonb_build_object('note','Private match','amount',1,'currency','TWD',
    'ts',date_trunc('day',now(),'Asia/Taipei'),'payer_email','b@example.test','scope','personal',
    'category_id',cat,'shares_json','{"b@example.test":1}'::jsonb);
  h jsonb := p || '{"scope":"household","shares_json":{"a@example.test":1,"b@example.test":0}}'::jsonb;
  private_id uuid;
  result jsonb;
  actor jsonb;
  phase text;
begin
  perform set_config('request.jwt.claims',b::text,true);
  insert into categories(id,name) values(cat,'Disposable category');
  perform set_config('request.jwt.claims',(b||oauth)::text,true);
  private_id := (create_expense_draft('private','h',p,p)->>'id')::uuid;
  foreach phase in array array['pending','posted'] loop
    foreach actor in array array[a,b] loop
      perform set_config('request.jwt.claims',(actor||oauth)::text,true);
      result := create_expense_draft(phase,'h',h,h);
      assert result @> '{"possible_duplicate":false}';
      perform set_config('request.jwt.claims',actor::text,true);
      perform reject_expense_draft((result->>'id')::uuid);
    end loop;
    if phase='pending' then
      perform approve_expense_draft(private_id);
    end if;
  end loop;
  -- Only rejected household drafts reference this second category.
  cat := gen_random_uuid();
  insert into categories(id,name) values(cat,'Rejected only');
  h := h || jsonb_build_object('category_id',cat);
  perform set_config('request.jwt.claims',(b||oauth)::text,true);
  -- The matching household drafts from both phases were rejected.
  assert create_expense_draft('explicit','h',h,jsonb_build_object('date',(now() at time zone 'Asia/Taipei')::date))
    @> '{"possible_duplicate":false}';
  perform pg_temp.expect_error(format('select create_expense_draft(''explicit'',''h'',%L,%L)',
    h||jsonb_build_object('ts',date_trunc('day',now(),'Asia/Taipei')-interval '24 hours'),
    jsonb_build_object('date',(now() at time zone 'Asia/Taipei')::date-1)),'PT409','idempotency_conflict');
  perform set_config('request.jwt.claims',b::text,true);
  perform reject_expense_draft((select id from expense_drafts where idempotency_key='explicit'));
  insert into expenses(ts,payer_email,amount,currency,scope,shares_json,note)
    values((h->>'ts')::timestamptz,'b@example.test',1,'USD','household',h->'shares_json',h->>'note');
  perform set_config('request.jwt.claims',(b||oauth)::text,true);
  result := create_expense_draft('discard','h',h,'{}');
  assert result @> '{"possible_duplicate":false}';
  assert result->'request_fingerprint'->'date' = 'null'::jsonb;
  assert create_expense_draft('discard','h',h,'{}') @> '{"replayed":true}';
  perform pg_temp.expect_error(format('select create_expense_draft(''discard'',''h'',%L,%L)',
    h,jsonb_build_object('date',(now() at time zone 'Asia/Taipei')::date)),'PT409','idempotency_conflict');
  perform set_config('request.jwt.claims',b::text,true);
  perform reject_expense_draft((result->>'id')::uuid);
  delete from categories where id=cat;
  assert found;
  assert exists(select from expense_drafts where category_id=cat and status='rejected');
end $$;
rollback;
