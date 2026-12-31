begin;

create function public.is_oauth_client_token() returns boolean
language sql stable set search_path = public, pg_temp as $$
  select coalesce(jsonb_typeof(auth.jwt()->'client_id') = 'string', false)
    and coalesce(auth.jwt()->>'client_id','') ~ '[^[:space:]]'
$$;

-- Restrictive policies compose with existing allowlist and owner policies.
create policy web_insert on public.expenses as restrictive for insert
  with check (not public.is_oauth_client_token());
create policy web_update on public.expenses as restrictive for update
  using (not public.is_oauth_client_token())
  with check (not public.is_oauth_client_token());
create policy web_delete on public.expenses as restrictive for delete
  using (not public.is_oauth_client_token());
create policy web_insert on public.scheduled_expenses as restrictive for insert
  with check (not public.is_oauth_client_token());
create policy web_update on public.scheduled_expenses as restrictive for update
  using (not public.is_oauth_client_token())
  with check (not public.is_oauth_client_token());
create policy web_delete on public.scheduled_expenses as restrictive for delete
  using (not public.is_oauth_client_token());
create policy web_insert on public.categories as restrictive for insert
  with check (not public.is_oauth_client_token());
create policy web_update on public.categories as restrictive for update
  using (not public.is_oauth_client_token())
  with check (not public.is_oauth_client_token());
create policy web_delete on public.categories as restrictive for delete
  using (not public.is_oauth_client_token());

-- Preserve signatures, ownership and ACLs. Only the entry guard changes.
create or replace function public.consume_semantic_entry_quota() returns boolean
language plpgsql security definer set search_path='' as $$
declare caller uuid := auth.uid(); affected integer;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
 if caller is null then raise sqlstate 'PT401' using message='Authentication required'; end if;
 if not exists(select 1 from public.app_settings where id=true and (auth.jwt()->>'email')=any(allowed_emails)) then
  raise sqlstate 'PT403' using message='Membership required';
 end if;
 insert into public.semantic_entry_quota(user_id,day,count)
 values(caller,(now() at time zone 'Asia/Taipei')::date,1)
 on conflict(user_id,day) do update set count=public.semantic_entry_quota.count+1 where public.semantic_entry_quota.count<100;
 get diagnostics affected = row_count;
 return affected=1;
end;
$$;

CREATE OR REPLACE FUNCTION "public"."fn_insert_expense"("p_ts" timestamp with time zone, "p_payer_email" "public"."citext", "p_amount" numeric, "p_currency" "text", "p_category_id" "uuid", "p_note" "text", "p_shares_json" "jsonb", "p_meta" "jsonb" DEFAULT '{}'::"jsonb", "p_scope" "text" DEFAULT 'household'::"text") RETURNS "uuid"
    LANGUAGE "plpgsql" SECURITY DEFINER
    SET "search_path" TO 'public'
    AS $$
declare new_id uuid;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
  if p_scope not in ('household','personal') then
    raise exception 'invalid scope: %', p_scope;
  end if;

  insert into public.expenses (ts, payer_email, amount, currency, category_id, note, shares_json, meta, scope)
  values (coalesce(p_ts, now()), p_payer_email, p_amount, coalesce(p_currency,'TWD'), p_category_id, p_note, p_shares_json, p_meta, p_scope)
  returning id into new_id;

  return new_id;
end $$;

CREATE OR REPLACE FUNCTION "public"."fn_mark_settled_ids"("p_viewer_email" "public"."citext", "p_ids" "uuid"[], "p_is_settled" boolean DEFAULT true) RETURNS integer
    LANGUAGE "plpgsql" SECURITY DEFINER
    SET "search_path" TO 'public'
    AS $$
declare
  v_count integer;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
  update public.expenses e
     set is_settled = p_is_settled,
         updated_at = now()
   where e.id = any(p_ids)
     and (
       e.payer_email = p_viewer_email
       or e.shares_json ? p_viewer_email
     );

  get diagnostics v_count = row_count;
  return v_count;
end $$;

CREATE OR REPLACE FUNCTION "public"."fn_mark_settled_range"("p_viewer_email" "public"."citext", "p_start" timestamp with time zone, "p_end" timestamp with time zone, "p_scope" "text" DEFAULT 'all'::"text", "p_is_settled" boolean DEFAULT true) RETURNS integer
    LANGUAGE "plpgsql" SECURITY DEFINER
    SET "search_path" TO 'public'
    AS $$
declare
  v_count integer;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
  if p_scope not in ('all','household','personal') then
    raise exception 'invalid scope: %', p_scope;
  end if;

  update public.expenses e
     set is_settled = p_is_settled,
         updated_at = now()
   where e.ts >= p_start
     and e.ts <  p_end
     and (p_scope = 'all' or e.scope = p_scope)
     and (
       e.payer_email = p_viewer_email
       or e.shares_json ? p_viewer_email
     );

  get diagnostics v_count = row_count;
  return v_count;
end $$;

CREATE OR REPLACE FUNCTION "public"."fn_toggle_settled_ids"("p_viewer_email" "public"."citext", "p_ids" "uuid"[]) RETURNS integer
    LANGUAGE "plpgsql" SECURITY DEFINER
    SET "search_path" TO 'public'
    AS $$
declare
  v_count integer;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
  update public.expenses e
     set is_settled = not e.is_settled,
         updated_at = now()
   where e.id = any(p_ids)
     and (
       e.payer_email = p_viewer_email
       or e.shares_json ? p_viewer_email
     );

  get diagnostics v_count = row_count;
  return v_count;
end $$;

create or replace function public.create_semantic_expense(p_request_id uuid,p_input_hash text,p_expense jsonb) returns jsonb
language plpgsql security definer set search_path='' as $$
declare
 caller uuid := auth.uid(); caller_email text := auth.jwt()->>'email'; allowed text[];
 saved public.semantic_entry_requests%rowtype; created public.expenses%rowtype;
 amount_value numeric; timestamp_value timestamptz; share_total numeric; share_count integer;
 share record; snapshot jsonb;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
 if caller is null then raise sqlstate 'PT401' using message='Authentication required'; end if;
 select allowed_emails into allowed from public.app_settings where id=true;
 if caller_email is null or allowed is null or not(caller_email=any(allowed)) then raise sqlstate 'PT403' using message='Membership required'; end if;
 if p_request_id is null or p_input_hash is null or p_input_hash !~ '^[0-9a-f]{64}$' then raise sqlstate 'PT400' using message='Invalid request identity'; end if;
 insert into public.semantic_entry_requests(user_id,request_id,input_hash)
 values(caller,p_request_id,p_input_hash) on conflict(user_id,request_id) do nothing;
 select * into strict saved from public.semantic_entry_requests where user_id=caller and request_id=p_request_id for update;
 if saved.input_hash<>p_input_hash then raise sqlstate 'PT409' using message='Request text conflict'; end if;
 if saved.result is not null then return jsonb_build_object('expense',saved.result,'replayed',true); end if;
 if jsonb_typeof(p_expense) is distinct from 'object' or
 not(p_expense ?& array['note','amount','currency','ts','payer_email','scope','shares_json','category_id','is_settled']) or
 (select count(*) from jsonb_object_keys(p_expense))<>9 then raise sqlstate 'PT422' using message='Invalid expense fields'; end if;
 if jsonb_typeof(p_expense->'note') is distinct from 'string' or length(btrim(p_expense->>'note'))=0 or
 jsonb_typeof(p_expense->'amount') is distinct from 'number' or
 p_expense->>'currency' is distinct from 'TWD' or
 p_expense->>'scope' not in ('personal','household') or p_expense->>'scope' is null or
 not coalesce((p_expense->>'payer_email')=any(allowed),false) or
 jsonb_typeof(p_expense->'is_settled') is distinct from 'boolean' or
 jsonb_typeof(p_expense->'ts') is distinct from 'string' or
 jsonb_typeof(p_expense->'category_id') is distinct from 'string' or
 jsonb_typeof(p_expense->'shares_json') is distinct from 'object' then raise sqlstate 'PT422' using message='Invalid expense values'; end if;
 amount_value := (p_expense->>'amount')::numeric;
 if amount_value<=0 or amount_value>9007199254740991 or trunc(amount_value)<>amount_value then raise sqlstate 'PT422' using message='Invalid amount'; end if;
 timestamp_value := (p_expense->>'ts')::timestamptz;
 if not isfinite(timestamp_value) or (timestamp_value at time zone 'Asia/Taipei')::time<>'00:00:00'::time or
 (timestamp_value at time zone 'Asia/Taipei')::date>(now() at time zone 'Asia/Taipei')::date then raise sqlstate 'PT422' using message='Invalid expense date'; end if;
 if not exists(select 1 from public.categories where id=(p_expense->>'category_id')::uuid and kind='expense') then raise sqlstate 'PT422' using message='Invalid category'; end if;
 share_total:=0; share_count:=0;
 for share in select key,value from jsonb_each(p_expense->'shares_json') loop
  if not(share.key=any(allowed)) or jsonb_typeof(share.value)<>'number' then raise sqlstate 'PT422' using message='Invalid share member'; end if;
  if (share.value::text)::numeric<0 or trunc((share.value::text)::numeric)<>(share.value::text)::numeric then raise sqlstate 'PT422' using message='Invalid share amount'; end if;
  share_total:=share_total+(share.value::text)::numeric; share_count:=share_count+1;
 end loop;
 if share_total<>amount_value or share_count=0 then raise sqlstate 'PT422' using message='Invalid share total'; end if;
 if p_expense->>'scope'='personal' then
  if p_expense->>'payer_email'<>caller_email or p_expense->'shares_json'<>jsonb_build_object(caller_email,amount_value) or
   (p_expense->>'is_settled')::boolean is distinct from true then raise sqlstate 'PT422' using message='Invalid personal expense'; end if;
 else
  if share_count<2 or (p_expense->>'is_settled')::boolean is distinct from false then raise sqlstate 'PT422' using message='Invalid household expense'; end if;
 end if;
 insert into public.expenses(note,amount,currency,ts,payer_email,scope,shares_json,category_id,is_settled)
 values(btrim(p_expense->>'note'),amount_value,'TWD',timestamp_value,p_expense->>'payer_email',p_expense->>'scope',p_expense->'shares_json',(p_expense->>'category_id')::uuid,(p_expense->>'is_settled')::boolean)
 returning * into created;
 snapshot:=jsonb_strip_nulls(to_jsonb(created));
 update public.semantic_entry_requests set expense_id=created.id,result=snapshot where user_id=caller and request_id=p_request_id;
 return jsonb_build_object('expense',snapshot,'replayed',false);
end;
$$;

create or replace function public.create_semantic_expenses(p_request_id uuid,p_input_hash text,p_expenses jsonb) returns jsonb
language plpgsql security definer set search_path='' as $$
declare
 caller uuid := auth.uid(); caller_email text := auth.jwt()->>'email'; allowed text[];
 saved public.semantic_entry_requests%rowtype; created public.expenses%rowtype;
 amount_value numeric; timestamp_value timestamptz; local_value timestamp; category_value uuid; share_total numeric; share_count integer;
 share record; snapshot jsonb := '[]'::jsonb; p_expense jsonb; i integer;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
 if caller is null then raise sqlstate 'PT401' using message='Authentication required'; end if;
 select allowed_emails into allowed from public.app_settings where id=true;
 if caller_email is null or allowed is null or not(caller_email=any(allowed)) then raise sqlstate 'PT403' using message='Membership required'; end if;
 if p_request_id is null or p_input_hash is null or p_input_hash !~ '^[0-9a-f]{64}$' then raise sqlstate 'PT400' using message='Invalid request identity'; end if;
 insert into public.semantic_entry_requests(user_id,request_id,input_hash)
 values(caller,p_request_id,p_input_hash) on conflict(user_id,request_id) do nothing;
 select * into strict saved from public.semantic_entry_requests where user_id=caller and request_id=p_request_id for update;
 if saved.input_hash<>p_input_hash then raise sqlstate 'PT409' using message='Request text conflict'; end if;
 if saved.result is not null then
  if jsonb_typeof(saved.result->'batch')='boolean' and (saved.result->>'batch')::boolean then
   return jsonb_build_object('expenses',saved.result->'expenses','replayed',true);
  end if;
  raise sqlstate 'PT409' using message='Request text conflict';
 end if;
 if jsonb_typeof(p_expenses) is distinct from 'array' then
  raise sqlstate 'PT422' using message='Invalid expense batch';
 end if;
 if jsonb_array_length(p_expenses)<1 or jsonb_array_length(p_expenses)>20 then
  raise sqlstate 'PT422' using message='Invalid expense batch';
 end if;
 for i in 0..jsonb_array_length(p_expenses)-1 loop
 p_expense:=p_expenses->i;
 if jsonb_typeof(p_expense) is distinct from 'object' or
 not(p_expense ?& array['note','amount','currency','ts','payer_email','scope','shares_json','category_id','is_settled']) or
 (select count(*) from jsonb_object_keys(p_expense))<>9 then raise sqlstate 'PT422' using message='Invalid expense fields', detail=jsonb_build_object('index',i)::text; end if;
 if jsonb_typeof(p_expense->'note') is distinct from 'string' or length(btrim(p_expense->>'note'))=0 or
 jsonb_typeof(p_expense->'amount') is distinct from 'number' or
 p_expense->>'currency' is distinct from 'TWD' or
 p_expense->>'scope' not in ('personal','household') or p_expense->>'scope' is null or
 not coalesce((p_expense->>'payer_email')=any(allowed),false) or
 jsonb_typeof(p_expense->'is_settled') is distinct from 'boolean' or
 jsonb_typeof(p_expense->'ts') is distinct from 'string' or
 jsonb_typeof(p_expense->'category_id') is distinct from 'string' or
 jsonb_typeof(p_expense->'shares_json') is distinct from 'object' then raise sqlstate 'PT422' using message='Invalid expense values', detail=jsonb_build_object('index',i)::text; end if;
 amount_value := (p_expense->>'amount')::numeric;
 if amount_value<=0 or amount_value>9999999999 or trunc(amount_value)<>amount_value then raise sqlstate 'PT422' using message='Invalid amount', detail=jsonb_build_object('index',i)::text; end if;
 begin
  timestamp_value := (p_expense->>'ts')::timestamptz;
  local_value := timestamp_value at time zone 'Asia/Taipei';
 exception when invalid_datetime_format or datetime_field_overflow or invalid_time_zone_displacement_value then
  raise sqlstate 'PT422' using message='Invalid expense date', detail=jsonb_build_object('index',i)::text;
 end;
 if not isfinite(local_value) or local_value::time<>'00:00:00'::time or
 local_value::date>(now() at time zone 'Asia/Taipei')::date then raise sqlstate 'PT422' using message='Invalid expense date', detail=jsonb_build_object('index',i)::text; end if;
 begin
  category_value := (p_expense->>'category_id')::uuid;
 exception when invalid_text_representation then
  raise sqlstate 'PT422' using message='Invalid category', detail=jsonb_build_object('index',i)::text;
 end;
 if not exists(select 1 from public.categories where id=category_value and kind='expense') then raise sqlstate 'PT422' using message='Invalid category', detail=jsonb_build_object('index',i)::text; end if;
 share_total:=0; share_count:=0;
 for share in select key,value from jsonb_each(p_expense->'shares_json') loop
  if not(share.key=any(allowed)) or jsonb_typeof(share.value)<>'number' then raise sqlstate 'PT422' using message='Invalid share member', detail=jsonb_build_object('index',i)::text; end if;
  if (share.value::text)::numeric<0 or trunc((share.value::text)::numeric)<>(share.value::text)::numeric then raise sqlstate 'PT422' using message='Invalid share amount', detail=jsonb_build_object('index',i)::text; end if;
  share_total:=share_total+(share.value::text)::numeric; share_count:=share_count+1;
 end loop;
 if share_total<>amount_value or share_count=0 then raise sqlstate 'PT422' using message='Invalid share total', detail=jsonb_build_object('index',i)::text; end if;
 if p_expense->>'scope'='personal' then
  if p_expense->>'payer_email'<>caller_email or p_expense->'shares_json'<>jsonb_build_object(caller_email,amount_value) or
   (p_expense->>'is_settled')::boolean is distinct from true then raise sqlstate 'PT422' using message='Invalid personal expense', detail=jsonb_build_object('index',i)::text; end if;
 else
  if share_count<2 or (p_expense->>'is_settled')::boolean is distinct from false then raise sqlstate 'PT422' using message='Invalid household expense', detail=jsonb_build_object('index',i)::text; end if;
 end if;
 insert into public.expenses(note,amount,currency,ts,payer_email,scope,shares_json,category_id,is_settled)
 values(btrim(p_expense->>'note'),amount_value,'TWD',timestamp_value,p_expense->>'payer_email',p_expense->>'scope',p_expense->'shares_json',category_value,(p_expense->>'is_settled')::boolean)
 returning * into created;
 snapshot:=snapshot || jsonb_build_array(jsonb_strip_nulls(to_jsonb(created)));
 end loop;
 update public.semantic_entry_requests set expense_id=null,result=jsonb_build_object('batch',true,'expenses',snapshot) where user_id=caller and request_id=p_request_id;
 return jsonb_build_object('expenses',snapshot,'replayed',false);
end;
$$;

create or replace function public.create_semantic_scheduled_expense(p_request_id uuid,p_input_hash text,p_schedule jsonb) returns jsonb
language plpgsql security definer set search_path='' as $$
declare
 caller uuid := auth.uid(); caller_email text := auth.jwt()->>'email'; allowed text[];
 saved public.semantic_entry_requests%rowtype; created public.scheduled_expenses%rowtype;
 amount_value numeric; scheduled_value timestamptz; local_value timestamp; today_taipei date;
 category_value uuid; share_total numeric; share_count integer; share record;
 kind_value text; rule_value text; weekday_num numeric; month_day_num numeric;
 weekday_value integer; month_day_value integer; snapshot jsonb;
begin
  if public.is_oauth_client_token() then
    raise exception 'oauth_client_write_forbidden' using errcode = '42501';
  end if;
 if caller is null then raise sqlstate 'PT401' using message='Authentication required'; end if;
 select allowed_emails into allowed from public.app_settings where id=true;
 if caller_email is null or allowed is null or not(caller_email=any(allowed)) then raise sqlstate 'PT403' using message='Membership required'; end if;
 if p_request_id is null or p_input_hash is null or p_input_hash !~ '^[0-9a-f]{64}$' then raise sqlstate 'PT400' using message='Invalid request identity'; end if;
 insert into public.semantic_entry_requests(user_id,request_id,input_hash)
 values(caller,p_request_id,p_input_hash) on conflict(user_id,request_id) do nothing;
 select * into strict saved from public.semantic_entry_requests where user_id=caller and request_id=p_request_id for update;
 if saved.input_hash<>p_input_hash then raise sqlstate 'PT409' using message='Request text conflict'; end if;
 if saved.result is not null then
  if jsonb_typeof(saved.result->'scheduled')='boolean' and (saved.result->>'scheduled')::boolean
   and jsonb_typeof(saved.result->'scheduledExpense')='object' then
   return jsonb_build_object('scheduledExpense',saved.result->'scheduledExpense','replayed',true);
  end if;
  raise sqlstate 'PT409' using message='Request text conflict';
 end if;
 if jsonb_typeof(p_schedule) is distinct from 'object' then
  raise sqlstate 'PT422' using message='Invalid schedule payload';
 end if;
 if p_schedule ? 'owner_email' or p_schedule ? 'ownerEmail' then
  raise sqlstate 'PT422' using message='Owner field not allowed';
 end if;
 if not(p_schedule ?& array['note','amount','currency','scheduled_for','payer_email','scope','shares_json','category_id','kind','recurrence_rule','recurrence_weekday','recurrence_month_day'])
  or (select count(*) from jsonb_object_keys(p_schedule))<>12 then
  raise sqlstate 'PT422' using message='Invalid schedule fields';
 end if;
 if jsonb_typeof(p_schedule->'note') is distinct from 'string' or length(btrim(p_schedule->>'note'))=0
  or char_length(btrim(p_schedule->>'note'))>500
  or jsonb_typeof(p_schedule->'amount') is distinct from 'number'
  or p_schedule->>'currency' is distinct from 'TWD'
  or p_schedule->>'scope' not in ('personal','household') or p_schedule->>'scope' is null
  or jsonb_typeof(p_schedule->'payer_email') is distinct from 'string'
  or not coalesce((p_schedule->>'payer_email')=any(allowed),false)
  or jsonb_typeof(p_schedule->'scheduled_for') is distinct from 'string'
  or jsonb_typeof(p_schedule->'category_id') is distinct from 'string'
  or jsonb_typeof(p_schedule->'shares_json') is distinct from 'object'
  or jsonb_typeof(p_schedule->'kind') is distinct from 'string' then
  raise sqlstate 'PT422' using message='Invalid schedule values';
 end if;
 amount_value := (p_schedule->>'amount')::numeric;
 if amount_value<=0 or amount_value>9999999999 or trunc(amount_value)<>amount_value then
  raise sqlstate 'PT422' using message='Invalid amount';
 end if;
 kind_value := p_schedule->>'kind';
 if kind_value not in ('one_time','recurring') then
  raise sqlstate 'PT422' using message='Invalid schedule kind';
 end if;
 if kind_value='one_time' then
  if jsonb_typeof(p_schedule->'recurrence_rule') is distinct from 'null'
   or jsonb_typeof(p_schedule->'recurrence_weekday') is distinct from 'null'
   or jsonb_typeof(p_schedule->'recurrence_month_day') is distinct from 'null' then
   raise sqlstate 'PT422' using message='One-time schedule cannot have recurrence';
  end if;
  rule_value := null; weekday_value := null; month_day_value := null;
 else
  if jsonb_typeof(p_schedule->'recurrence_rule') is distinct from 'string' then
   raise sqlstate 'PT422' using message='Invalid recurrence rule';
  end if;
  rule_value := p_schedule->>'recurrence_rule';
  if rule_value='daily' then
   if jsonb_typeof(p_schedule->'recurrence_weekday') is distinct from 'null'
    or jsonb_typeof(p_schedule->'recurrence_month_day') is distinct from 'null' then
    raise sqlstate 'PT422' using message='Invalid daily recurrence fields';
   end if;
   weekday_value := null; month_day_value := null;
  elsif rule_value='weekly' then
   if jsonb_typeof(p_schedule->'recurrence_weekday') is distinct from 'number'
    or jsonb_typeof(p_schedule->'recurrence_month_day') is distinct from 'null' then
    raise sqlstate 'PT422' using message='Invalid weekly recurrence fields';
   end if;
   weekday_num := (p_schedule->>'recurrence_weekday')::numeric;
   if weekday_num<0 or weekday_num>6 or trunc(weekday_num)<>weekday_num then
    raise sqlstate 'PT422' using message='Invalid recurrence weekday';
   end if;
   weekday_value := weekday_num::integer; month_day_value := null;
  elsif rule_value='monthly' then
   if jsonb_typeof(p_schedule->'recurrence_month_day') is distinct from 'number'
    or jsonb_typeof(p_schedule->'recurrence_weekday') is distinct from 'null' then
    raise sqlstate 'PT422' using message='Invalid monthly recurrence fields';
   end if;
   month_day_num := (p_schedule->>'recurrence_month_day')::numeric;
   if month_day_num<1 or month_day_num>31 or trunc(month_day_num)<>month_day_num then
    raise sqlstate 'PT422' using message='Invalid recurrence month day';
   end if;
   weekday_value := null; month_day_value := month_day_num::integer;
  else
   raise sqlstate 'PT422' using message='Invalid recurrence rule';
  end if;
 end if;
 begin
  scheduled_value := (p_schedule->>'scheduled_for')::timestamptz;
  local_value := scheduled_value at time zone 'Asia/Taipei';
 exception when invalid_datetime_format or datetime_field_overflow or invalid_time_zone_displacement_value then
  raise sqlstate 'PT422' using message='Invalid scheduled date';
 end;
 today_taipei := (now() at time zone 'Asia/Taipei')::date;
 if not isfinite(local_value) or local_value::time<>'00:00:00'::time then
  raise sqlstate 'PT422' using message='Invalid scheduled date';
 end if;
 if kind_value='one_time' and local_value::date<=today_taipei then
  raise sqlstate 'PT422' using message='One-time schedule must be in the future';
 end if;
 if kind_value='recurring' and local_value::date<today_taipei then
  raise sqlstate 'PT422' using message='Recurring schedule cannot start in the past';
 end if;
 begin
  category_value := (p_schedule->>'category_id')::uuid;
 exception when invalid_text_representation then
  raise sqlstate 'PT422' using message='Invalid category';
 end;
 if not exists(select 1 from public.categories where id=category_value and kind='expense') then
  raise sqlstate 'PT422' using message='Invalid category';
 end if;
 share_total:=0; share_count:=0;
 for share in select key,value from jsonb_each(p_schedule->'shares_json') loop
  if not(share.key=any(allowed)) or jsonb_typeof(share.value)<>'number' then
   raise sqlstate 'PT422' using message='Invalid share member';
  end if;
  if (share.value::text)::numeric<0 or trunc((share.value::text)::numeric)<>(share.value::text)::numeric then
   raise sqlstate 'PT422' using message='Invalid share amount';
  end if;
  share_total:=share_total+(share.value::text)::numeric; share_count:=share_count+1;
 end loop;
 if share_total<>amount_value or share_count=0 then
  raise sqlstate 'PT422' using message='Invalid share total';
 end if;
 if p_schedule->>'scope'='personal' then
  if p_schedule->>'payer_email'<>caller_email or p_schedule->'shares_json'<>jsonb_build_object(caller_email,amount_value) then
   raise sqlstate 'PT422' using message='Invalid personal schedule';
  end if;
 else
  if share_count<2 then
   raise sqlstate 'PT422' using message='Invalid household schedule';
  end if;
 end if;
 insert into public.scheduled_expenses(
  owner_email,payer_email,note,amount,currency,scheduled_for,timezone,scope,shares_json,category_id,
  kind,recurrence_rule,recurrence_weekday,recurrence_month_day,status,created_expense_id
 )
 values(
  caller_email,p_schedule->>'payer_email',btrim(p_schedule->>'note'),amount_value,'TWD',scheduled_value,
  'Asia/Taipei',p_schedule->>'scope',p_schedule->'shares_json',category_value,
  kind_value,rule_value,weekday_value,month_day_value,'pending',null
 )
 returning * into created;
 snapshot:=to_jsonb(created);
 update public.semantic_entry_requests
  set expense_id=null,result=jsonb_build_object('scheduled',true,'scheduledExpense',snapshot)
  where user_id=caller and request_id=p_request_id;
 return jsonb_build_object('scheduledExpense',snapshot,'replayed',false);
end;
$$;

create table public.expense_drafts (
  id uuid primary key default gen_random_uuid(),
  created_by uuid not null,
  created_by_email citext not null,
  source_client_id text not null,
  idempotency_key text not null,
  input_hash text not null,
  status text not null default 'pending' check (status in ('pending','approved','rejected')),
  note text not null,
  amount numeric(12,2) not null,
  currency text not null default 'TWD',
  ts timestamptz not null,
  payer_email citext not null,
  scope text not null check (scope in ('personal','household')),
  shares_json jsonb not null,
  category_id uuid not null,
  original_payload jsonb not null,
  request_fingerprint jsonb not null,
  possible_duplicate boolean not null default false,
  reviewed_by_email citext,
  reviewed_at timestamptz,
  reject_reason text,
  approved_expense_id uuid,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  expires_at timestamptz not null default now() + interval '30 days',
  unique (created_by, source_client_id, idempotency_key)
);
create index drafts_daily on public.expense_drafts (created_by, ((created_at at time zone 'Asia/Taipei')::date));
create index drafts_pending on public.expense_drafts (created_by, expires_at) where status='pending';
create index drafts_inbox on public.expense_drafts (status, created_at desc);
create index drafts_duplicate on public.expense_drafts (payer_email, amount, ts) where status='pending';
create index expenses_duplicate on public.expenses (payer_email, amount, ts);

alter table public.expense_drafts enable row level security;
revoke all on table public.expense_drafts from public, anon, authenticated;
grant select on table public.expense_drafts to authenticated;
create policy drafts_visible on public.expense_drafts for select to authenticated using (
  public.email_allowed() and
  (scope='household' or created_by_email=lower(coalesce(auth.jwt()->>'email',''))::citext)
);

-- Validate before assigning numeric(12,2), which would round fractional input.
create function public.validate_draft_expense(p jsonb) returns public.expenses
language plpgsql set search_path = public, pg_temp as $$
declare
  e public.expenses;
  allowed text[];
  local_ts timestamp;
  total numeric;
  members integer;
begin
  select allowed_emails into allowed from public.app_settings where id;
  if jsonb_typeof(p) is distinct from 'object' or
     not (p ?& array['note','amount','currency','ts','payer_email','scope','shares_json','category_id']) or
     jsonb_typeof(p->'note') is distinct from 'string' or btrim(p->>'note')='' or
     jsonb_typeof(p->'amount') is distinct from 'number' or
     p->>'currency' is distinct from 'TWD' or
     not coalesce(p->>'scope' in ('personal','household'),false) or
     jsonb_typeof(p->'payer_email') is distinct from 'string' or
     not coalesce((p->>'payer_email')=any(allowed),false) or
     jsonb_typeof(p->'ts') is distinct from 'string' or
     jsonb_typeof(p->'category_id') is distinct from 'string' or
     jsonb_typeof(p->'shares_json') is distinct from 'object' then
    raise sqlstate 'PT422' using message='Invalid expense values';
  end if;
  if (select count(*) from jsonb_object_keys(p - 'is_settled')) <> 8 or
     (p ? 'is_settled' and p->'is_settled' is distinct from to_jsonb(p->>'scope'='personal')) then
    raise sqlstate 'PT422' using message='Invalid expense fields';
  end if;
  total := (p->>'amount')::numeric;
  if total<=0 or total>9999999999 or total<>trunc(total) then
    raise sqlstate 'PT422' using message='Invalid amount';
  end if;
  e := jsonb_populate_record(null::public.expenses,p);
  e.note := btrim(e.note);
  e.is_settled := e.scope='personal';
  local_ts := e.ts at time zone 'Asia/Taipei';
  if not isfinite(local_ts) or local_ts::time <> time '00:00' or
     local_ts::date > (now() at time zone 'Asia/Taipei')::date then
    raise sqlstate 'PT422' using message='Invalid expense date';
  end if;
  if not exists(select from public.categories where id=e.category_id and kind='expense') then
    raise sqlstate 'PT422' using message='Invalid category';
  end if;
  if exists(select from jsonb_each(e.shares_json)
            where not coalesce(key=any(allowed),false) or jsonb_typeof(value)<>'number'
               or value::numeric<0 or value::numeric<>trunc(value::numeric)) then
    raise sqlstate 'PT422' using message='Invalid share';
  end if;
  select count(*),sum(value::numeric) into members,total from jsonb_each(e.shares_json);
  if total is distinct from e.amount or (e.scope='household' and members<2) or
     (e.scope='personal' and (e.payer_email<>public.current_email() or
       e.shares_json<>jsonb_build_object(e.payer_email::text,e.amount))) then
    raise sqlstate 'PT422' using message='Invalid expense split';
  end if;
  return e;
exception when data_exception then
  raise sqlstate 'PT422' using message='Invalid expense values';
end;
$$;
revoke all on function public.validate_draft_expense(jsonb) from public, anon, authenticated;

create function public.create_expense_draft(
  p_idempotency_key text, p_input_hash text, p_expense jsonb, p_original_payload jsonb
) returns jsonb language plpgsql security definer set search_path = public, pg_temp as $$
declare
  caller uuid := auth.uid();
  email citext := public.current_email();
  client text := nullif(btrim(coalesce(auth.jwt()->>'client_id', '')), '');
  fingerprint jsonb;
  d public.expense_drafts;
  e public.expenses;
  duplicate_found boolean;
  next_midnight timestamptz;
begin
  if caller is null or email is null or not public.email_allowed() or
     jsonb_typeof(auth.jwt()->'client_id') is distinct from 'string' or
     client is null or client !~ '[^[:space:]]' then
    raise insufficient_privilege using message='oauth_client_required';
  end if;
  if nullif(btrim(p_idempotency_key),'') is null or char_length(p_idempotency_key)>200 or
     nullif(btrim(p_input_hash),'') is null then
    raise sqlstate 'PT400' using message='Invalid request identity';
  end if;
  if jsonb_typeof(p_original_payload) is distinct from 'object' then
    raise sqlstate 'PT422' using message='Original payload must be an object';
  end if;
  -- One lock across all clients of this user, before replay and both quotas.
  perform pg_advisory_xact_lock(hashtextextended(caller::text,155));
  e := public.validate_draft_expense(p_expense);
  -- Snapshot validated fields independently of subsequent review edits.
  -- Only an explicit date key counts, even if Taipei midnight passed before the RPC.
  fingerprint := jsonb_build_object(
    'note',e.note,'amount',e.amount,'currency',e.currency,'payer_email',e.payer_email,
    'scope',e.scope,'shares_json',e.shares_json,'category_id',e.category_id,
    'date',case when p_original_payload ? 'date' then (e.ts at time zone 'Asia/Taipei')::date end);
  select * into d from public.expense_drafts
    where created_by=caller and source_client_id=client and idempotency_key=p_idempotency_key;
  if found then
    if d.input_hash<>p_input_hash or d.request_fingerprint<>fingerprint then
      raise sqlstate 'PT409' using message='idempotency_conflict';
    end if;
    return to_jsonb(d) || jsonb_build_object('replayed',true);
  end if;
  if (select count(*) from public.expense_drafts where created_by=caller and
      (created_at at time zone 'Asia/Taipei')::date=(now() at time zone 'Asia/Taipei')::date)>=50 then
    raise sqlstate 'PT429' using message='daily_draft_limit_exceeded';
  end if;
  if (select count(*) from public.expense_drafts where created_by=caller and
      status='pending' and expires_at>now())>=100 then
    raise sqlstate 'PT429' using message='pending_draft_limit_exceeded';
  end if;
  -- Validated timestamps are Taipei midnight. Posted expenses may include a time.
  next_midnight := ((e.ts at time zone 'Asia/Taipei')::date + 1)::timestamp at time zone 'Asia/Taipei';
  duplicate_found := exists(
    select from public.expense_drafts x where x.status='pending' and x.expires_at>now()
      and (x.scope='household' or (e.scope='personal' and x.created_by_email=email))
      and x.amount=e.amount and x.currency=e.currency and x.payer_email=e.payer_email and btrim(x.note)=e.note
      and x.ts>=e.ts and x.ts<next_midnight
  ) or exists(
    select from public.expenses x where (x.scope='household' or (e.scope='personal' and x.payer_email=email))
      and x.amount=e.amount and x.currency=e.currency and x.payer_email=e.payer_email and btrim(x.note)=e.note
      and x.ts>=e.ts and x.ts<next_midnight
  );
  insert into public.expense_drafts(created_by,created_by_email,source_client_id,idempotency_key,
    input_hash,note,amount,currency,ts,payer_email,scope,shares_json,category_id,original_payload,
    request_fingerprint,possible_duplicate)
  values(caller,email,client,p_idempotency_key,p_input_hash,e.note,e.amount,e.currency,e.ts,
    e.payer_email,e.scope,e.shares_json,e.category_id,p_original_payload,fingerprint,duplicate_found) returning * into d;
  return to_jsonb(d) || jsonb_build_object('replayed',false);
end;
$$;

-- Invoker-only helper called under the review RPC owner's privileges.
create function public.lock_review_draft(p_id uuid) returns public.expense_drafts
language plpgsql set search_path = public, pg_temp as $$
declare
  d public.expense_drafts;
begin
  if auth.uid() is null or public.current_email() is null or not public.email_allowed()
     or public.is_oauth_client_token() then
    raise insufficient_privilege using message='web_session_required';
  end if;
  select * into d from public.expense_drafts where id=p_id for update;
  if not found or (d.scope='personal' and d.created_by_email<>public.current_email()) then
    raise insufficient_privilege using message='draft_not_found';
  end if;
  if d.status='pending' and d.expires_at<=now() then
    raise exception 'draft_expired';
  end if;
  return d;
end;
$$;
revoke all on function public.lock_review_draft(uuid) from public, anon, authenticated;

create function public.approve_expense_draft(p_draft_id uuid, p_expense jsonb default null)
returns public.expense_drafts language plpgsql security definer set search_path = public, pg_temp as $$
declare
  d public.expense_drafts := public.lock_review_draft(p_draft_id);
  e public.expenses;
  expense_id uuid;
begin
  if d.status='approved' then return d; end if;
  if d.status='rejected' then raise exception 'draft_already_rejected'; end if;
  e := public.validate_draft_expense(coalesce(p_expense,jsonb_build_object(
    'note',d.note,'amount',d.amount,'currency',d.currency,'ts',d.ts,'payer_email',d.payer_email,
    'scope',d.scope,'shares_json',d.shares_json,'category_id',d.category_id)));
  if e.scope is distinct from d.scope then
    raise sqlstate 'PT422' using message='Draft scope cannot change';
  end if;
  insert into public.expenses(note,amount,currency,ts,payer_email,scope,shares_json,category_id,is_settled)
  values(e.note,e.amount,e.currency,e.ts,e.payer_email,e.scope,e.shares_json,e.category_id,e.is_settled)
  returning id into expense_id;
  update public.expense_drafts set status='approved',approved_expense_id=expense_id,
    reviewed_by_email=public.current_email(),reviewed_at=now(),updated_at=now(),
    note=e.note,amount=e.amount,currency=e.currency,ts=e.ts,payer_email=e.payer_email,
    scope=e.scope,shares_json=e.shares_json,category_id=e.category_id
  where id=d.id returning * into d;
  return d;
end;
$$;

create function public.reject_expense_draft(p_draft_id uuid, p_reason text default null)
returns public.expense_drafts language plpgsql security definer set search_path = public, pg_temp as $$
declare
  d public.expense_drafts := public.lock_review_draft(p_draft_id);
begin
  if d.status='rejected' then return d; end if;
  if d.status='approved' then raise exception 'draft_already_approved'; end if;
  update public.expense_drafts set status='rejected',reject_reason=nullif(btrim(p_reason),''),
    reviewed_by_email=public.current_email(),reviewed_at=now(),updated_at=now()
  where id=d.id returning * into d;
  return d;
end;
$$;

revoke all on function public.create_expense_draft(text,text,jsonb,jsonb),
  public.approve_expense_draft(uuid,jsonb), public.reject_expense_draft(uuid,text) from public, anon;
grant execute on function public.create_expense_draft(text,text,jsonb,jsonb),
  public.approve_expense_draft(uuid,jsonb), public.reject_expense_draft(uuid,text) to authenticated;

notify pgrst, 'reload schema';
commit;
