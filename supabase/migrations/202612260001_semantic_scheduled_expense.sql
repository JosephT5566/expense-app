-- DRAFT: verified against disposable synthetic fixtures only.
-- Review the actual deployed schema/triggers/RLS/grants before applying outside tests.
begin;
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
revoke all on function public.create_semantic_scheduled_expense(uuid,text,jsonb) from public,anon;
grant execute on function public.create_semantic_scheduled_expense(uuid,text,jsonb) to authenticated;
notify pgrst,'reload schema';
commit;
