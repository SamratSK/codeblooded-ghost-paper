create schema ghost_paper_private;

create table public.exams (
  id uuid primary key default gen_random_uuid(),
  exam_number integer not null unique check (exam_number between 0 and 65535),
  title text not null check (length(trim(title)) between 1 and 160),
  status text not null default 'draft'
    check (status in ('draft', 'generating', 'generated', 'sealing', 'sealed', 'released')),
  seed bigint check (seed between 0 and 9007199254740991),
  bank_sha256 text check (bank_sha256 ~ '^[0-9a-f]{64}$'),
  unlock_at timestamptz,
  drand_round bigint check (drand_round > 0),
  release_mode text check (release_mode in ('drand-quicknet', 'local-clock-demo')),
  round_available boolean not null default false,
  approval_count integer not null default 0 check (approval_count between 0 and 5),
  last_error text,
  check (status = 'draft' or seed is not null),
  check (status in ('draft', 'generating') or bank_sha256 is not null),
  check (status in ('draft', 'generating', 'generated') or unlock_at is not null),
  check (status not in ('sealed', 'released') or release_mode is not null),
  check (release_mode is distinct from 'drand-quicknet' or drand_round is not null)
);

create table public.exam_roles (
  exam_id uuid not null references public.exams on delete cascade,
  user_id uuid not null references auth.users on delete cascade,
  role text not null,
  centre_number integer check (centre_number between 0 and 65535),
  trustee_slot integer check (trustee_slot between 1 and 5),
  primary key (exam_id, user_id),
  unique (exam_id, centre_number),
  unique (exam_id, trustee_slot),
  check (
    (role = 'organizer' and centre_number is null and trustee_slot is null) or
    (role = 'centre' and centre_number is not null and trustee_slot is null) or
    (role = 'trustee' and centre_number is null and trustee_slot is not null)
  )
);

create index exam_roles_user_id_idx on public.exam_roles (user_id, exam_id);

create table public.centre_packages (
  exam_id uuid not null,
  centre_number integer not null,
  package_path text not null,
  credential_path text not null,
  release_token text,
  primary key (exam_id, centre_number),
  foreign key (exam_id, centre_number)
    references public.exam_roles (exam_id, centre_number) on delete cascade,
  check (package_path = exam_id::text || '/centre-' ||
    lpad(centre_number::text, greatest(3, length(centre_number::text)), '0') || '.package.json'),
  check (credential_path = exam_id::text || '/centre-' ||
    lpad(centre_number::text, greatest(3, length(centre_number::text)), '0') || '.credential.json'),
  check (release_token is null or release_token ~ '^[A-Za-z0-9_-]{174}==$')
);

create table public.trustee_approvals (
  exam_id uuid not null,
  trustee_slot integer not null,
  share jsonb not null check (jsonb_typeof(share) = 'object' and octet_length(share::text) <= 8192),
  status text not null default 'pending' check (status in ('pending', 'accepted', 'rejected')),
  submitted_at timestamptz not null default clock_timestamp(),
  verified_at timestamptz,
  primary key (exam_id, trustee_slot),
  foreign key (exam_id, trustee_slot)
    references public.exam_roles (exam_id, trustee_slot) on delete cascade,
  check ((status = 'pending') = (verified_at is null))
);

create table public.release_events (
  id bigint generated always as identity primary key,
  exam_id uuid not null references public.exams on delete cascade,
  kind text not null,
  created_at timestamptz not null default clock_timestamp()
);

create index release_events_exam_time_idx on public.release_events (exam_id, created_at, id);

alter table public.exams enable row level security;
alter table public.exam_roles enable row level security;
alter table public.centre_packages enable row level security;
alter table public.trustee_approvals enable row level security;
alter table public.release_events enable row level security;

revoke all on public.exams, public.exam_roles, public.centre_packages,
  public.trustee_approvals, public.release_events from public, anon, authenticated;
-- The seed can reproduce every question assignment when the source bank is known.
grant select (id, exam_number, title, status, unlock_at, drand_round, release_mode,
  round_available, approval_count) on public.exams to authenticated;
grant select on public.exam_roles, public.centre_packages, public.release_events to authenticated;
grant select (exam_id, trustee_slot, status, submitted_at, verified_at)
  on public.trustee_approvals to authenticated;
grant select, insert, update, delete on public.exams, public.exam_roles,
  public.centre_packages, public.trustee_approvals, public.release_events to service_role;
grant usage on sequence public.release_events_id_seq to service_role;

-- A private lookup avoids recursively evaluating exam_roles' own policy.
create function ghost_paper_private.organized_exams()
returns setof uuid
language sql
stable
security definer
set search_path = ''
as $$
  select exam_id from public.exam_roles
  where user_id = (select auth.uid()) and role = 'organizer';
$$;

revoke all on schema ghost_paper_private from public, anon, authenticated;
revoke all on function ghost_paper_private.organized_exams() from public, anon, authenticated;
grant usage on schema ghost_paper_private to authenticated;
grant execute on function ghost_paper_private.organized_exams() to authenticated;

create policy "Read own role and roles for organized exams" on public.exam_roles
  for select to authenticated
  using (user_id = (select auth.uid()) or exam_id in (select ghost_paper_private.organized_exams()));

create policy "Read assigned exams" on public.exams
  for select to authenticated
  using (id in (select exam_id from public.exam_roles where user_id = (select auth.uid())));

create policy "Read only own sealed centre package" on public.centre_packages
  for select to authenticated
  using (
    exists (
      select 1
      from public.exam_roles assignment
      join public.exams exam on exam.id = assignment.exam_id
      where assignment.exam_id = centre_packages.exam_id
        and assignment.user_id = (select auth.uid())
        and assignment.centre_number = centre_packages.centre_number
        and exam.status in ('sealed', 'released')
    )
  );

create policy "Read own receipt and organized exam receipts" on public.trustee_approvals
  for select to authenticated
  using (
    exam_id in (select ghost_paper_private.organized_exams())
    or exists (
      select 1 from public.exam_roles assignment
      where assignment.exam_id = trustee_approvals.exam_id
        and assignment.user_id = (select auth.uid())
        and assignment.trustee_slot = trustee_approvals.trustee_slot
    )
  );

create policy "Read organized exam events" on public.release_events
  for select to authenticated
  using (exam_id in (select ghost_paper_private.organized_exams()));

insert into storage.buckets (id, name, public)
values ('ghost-paper', 'ghost-paper', false);

create policy "Read assigned Ghost Paper artifacts" on storage.objects
  for select to authenticated
  using (
    bucket_id = 'ghost-paper'
    and (
      exists (
        select 1
        from public.exam_roles assignment
        join public.exams exam on exam.id = assignment.exam_id
        where assignment.user_id = (select auth.uid())
          and case assignment.role
            when 'organizer' then
              objects.name = exam.id::text || '/bank.json' or
              (exam.status in ('generated', 'sealing', 'sealed', 'released')
                and objects.name = exam.id::text || '/batch.json')
            when 'trustee' then
              exam.status in ('sealed', 'released')
                and objects.name = exam.id::text || '/trustee-' || assignment.trustee_slot || '.json'
            else false
          end
      )
      or exists (
        select 1 from public.centre_packages package
        where objects.name in (package.package_path, package.credential_path)
      )
    )
  );

create function ghost_paper_private.guard_frozen_exam()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if old.bank_sha256 is not null
     and (old.bank_sha256, old.seed) is distinct from (new.bank_sha256, new.seed) then
    raise exception 'The certified batch is frozen';
  end if;
  if old.status in ('sealed', 'released')
     and (old.exam_number, old.unlock_at, old.drand_round, old.release_mode)
       is distinct from (new.exam_number, new.unlock_at, new.drand_round, new.release_mode) then
    raise exception 'The sealed release is frozen';
  end if;
  return new;
end;
$$;

create trigger guard_frozen_exam before update on public.exams
  for each row execute function ghost_paper_private.guard_frozen_exam();

create function ghost_paper_private.guard_issued_token()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if old.release_token is not null and old.release_token is distinct from new.release_token then
    raise exception 'The issued token is immutable';
  end if;
  return new;
end;
$$;

create trigger guard_issued_token before update of release_token on public.centre_packages
  for each row execute function ghost_paper_private.guard_issued_token();

create function ghost_paper_private.record_exam_events()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  event_kind text;
begin
  if TG_OP = 'INSERT' then
    insert into public.release_events (exam_id, kind) values (new.id, 'exam_created');
    return new;
  end if;

  if new.status is distinct from old.status then
    event_kind := case new.status
      when 'generating' then 'generation_requested'
      when 'generated' then case when old.status = 'generating' then 'batch_generated' end
      when 'sealing' then 'seal_requested'
      when 'sealed' then 'papers_sealed'
      when 'released' then 'release_published'
    end;
    if event_kind is not null then
      insert into public.release_events (exam_id, kind) values (new.id, event_kind);
    end if;
  end if;

  if new.round_available and not old.round_available then
    insert into public.release_events (exam_id, kind) values (new.id, 'round_available');
  end if;

  if new.last_error is not null and new.last_error is distinct from old.last_error then
    insert into public.release_events (exam_id, kind) values (new.id, 'worker_error');
  end if;
  return new;
end;
$$;

create trigger record_exam_events after insert or update on public.exams
  for each row execute function ghost_paper_private.record_exam_events();

create function public.request_generation(p_exam_id uuid, p_actor_id uuid, p_seed bigint)
returns void
language plpgsql
security invoker
set search_path = ''
as $$
declare
  exam public.exams%rowtype;
begin
  if not exists (
    select 1 from public.exam_roles
    where exam_id = p_exam_id and user_id = p_actor_id and role = 'organizer'
  ) then
    raise exception 'Organizer access required' using errcode = '42501';
  end if;
  if p_seed is null or p_seed not between 0 and 9007199254740991 then
    raise exception 'A valid generation seed is required' using errcode = '22023';
  end if;

  select * into exam from public.exams where id = p_exam_id for update;
  if exam.status = 'generating' and exam.seed = p_seed then
    return;
  end if;
  if exam.status <> 'draft' then
    raise exception 'This exam is no longer ready to generate';
  end if;
  if (select count(*) from public.exam_roles where exam_id = p_exam_id and role = 'centre')
       not between 1 and 500 then
    raise exception 'Assign 1 to 500 centres before generating';
  end if;

  update public.exams set status = 'generating', seed = p_seed, last_error = null
    where id = p_exam_id;
end;
$$;

create function public.request_seal(p_exam_id uuid, p_actor_id uuid, p_unlock_at timestamptz)
returns void
language plpgsql
security invoker
set search_path = ''
as $$
declare
  exam public.exams%rowtype;
  unlock_on timestamptz := date_trunc('second', p_unlock_at);
begin
  if not exists (
    select 1 from public.exam_roles
    where exam_id = p_exam_id and user_id = p_actor_id and role = 'organizer'
  ) then
    raise exception 'Organizer access required' using errcode = '42501';
  end if;

  -- The handoff uses whole Unix seconds. Keep the effective time at or after the request.
  if p_unlock_at > unlock_on then
    unlock_on := unlock_on + interval '1 second';
  end if;
  select * into exam from public.exams where id = p_exam_id for update;
  if exam.status = 'sealing' and exam.unlock_at = unlock_on then
    return;
  end if;
  if exam.status <> 'generated' then
    raise exception 'Generate a valid batch before sealing';
  end if;
  if unlock_on is null or not isfinite(unlock_on) or unlock_on <= clock_timestamp() then
    raise exception 'Choose a future release time' using errcode = '22023';
  end if;
  if (select count(*) from public.exam_roles where exam_id = p_exam_id and role = 'trustee') <> 5 then
    raise exception 'Assign all five trustee slots before sealing';
  end if;

  update public.exams
    set status = 'sealing', unlock_at = unlock_on, last_error = null
    where id = p_exam_id;
end;
$$;

create function public.submit_approval(p_exam_id uuid, p_actor_id uuid, p_share jsonb)
returns void
language plpgsql
security invoker
set search_path = ''
as $$
declare
  slot integer;
  exam_status text;
begin
  select trustee_slot into slot from public.exam_roles
    where exam_id = p_exam_id and user_id = p_actor_id and role = 'trustee';
  if slot is null then
    raise exception 'Trustee access required' using errcode = '42501';
  end if;

  select status into exam_status from public.exams where id = p_exam_id for update;
  if exam_status = 'released' and exists (
    select 1 from public.trustee_approvals
      where exam_id = p_exam_id and trustee_slot = slot and status = 'accepted'
  ) then
    return;
  end if;
  if exam_status <> 'sealed' then
    raise exception 'This exam is not accepting shares';
  end if;
  if jsonb_typeof(p_share) is distinct from 'object'
     or octet_length(p_share::text) > 8192
     or (p_share -> 'trustee') is distinct from to_jsonb(slot)
     or jsonb_typeof(p_share -> 'share') is distinct from 'string'
     or jsonb_typeof(p_share -> 'release_id') is distinct from 'string' then
    raise exception 'Upload this exam''s trustee JSON for your assigned slot' using errcode = '22023';
  end if;

  insert into public.trustee_approvals as existing (exam_id, trustee_slot, share)
    values (p_exam_id, slot, p_share)
    on conflict (exam_id, trustee_slot) do update
      set share = excluded.share,
          status = 'pending',
          submitted_at = greatest(clock_timestamp(), existing.submitted_at + interval '1 microsecond'),
          verified_at = null
      where existing.status <> 'accepted' and existing.share is distinct from excluded.share;
end;
$$;

create function public.verify_approval(
  p_exam_id uuid, p_trustee_slot integer, p_submitted_at timestamptz, p_accepted boolean
)
returns boolean
language plpgsql
security invoker
set search_path = ''
as $$
declare
  exam_status text;
begin
  select status into exam_status from public.exams where id = p_exam_id for update;
  if exam_status is distinct from 'sealed' then
    return false;
  end if;

  update public.trustee_approvals
    set status = case when p_accepted then 'accepted' else 'rejected' end, verified_at = clock_timestamp()
    where exam_id = p_exam_id and trustee_slot = p_trustee_slot
      and submitted_at = p_submitted_at and status = 'pending';
  if not found then
    return false;
  end if;

  update public.exams
    set approval_count = (select count(*) from public.trustee_approvals
      where exam_id = p_exam_id and status = 'accepted')
    where id = p_exam_id;
  insert into public.release_events (exam_id, kind)
    values (p_exam_id, case when p_accepted then 'approval_accepted' else 'approval_rejected' end);
  return true;
end;
$$;

create function public.publish_release(p_exam_id uuid, p_tokens jsonb)
returns jsonb
language plpgsql
security invoker
set search_path = ''
as $$
declare
  exam public.exams%rowtype;
  package_count integer;
  token_count integer;
  saved_tokens jsonb;
begin
  select * into exam from public.exams where id = p_exam_id for update;
  if not found then
    raise exception 'Unknown exam';
  end if;

  if exam.status <> 'released' then
    if exam.status <> 'sealed' or not exam.round_available or exam.unlock_at > clock_timestamp()
       or (select count(*) from public.trustee_approvals
           where exam_id = p_exam_id and status = 'accepted') < 3 then
      raise exception 'Release gates are not satisfied';
    end if;
    if jsonb_typeof(p_tokens) is distinct from 'object' then
      raise exception 'Publish a token for each centre';
    end if;

    select count(*) into package_count from public.centre_packages where exam_id = p_exam_id;
    select count(*) into token_count from jsonb_object_keys(p_tokens);
    if package_count = 0 or package_count <> token_count
       or package_count <> (select count(*) from public.exam_roles
                            where exam_id = p_exam_id and role = 'centre')
       or exists (
         select 1 from public.centre_packages package
         where exam_id = p_exam_id and
           (jsonb_typeof(p_tokens -> package.centre_number::text) is distinct from 'string'
            or (p_tokens ->> package.centre_number::text) !~ '^[A-Za-z0-9_-]{174}==$')
       ) then
      raise exception 'Publish exactly one signed token for every assigned centre';
    end if;

    update public.centre_packages as package
      set release_token = p_tokens ->> package.centre_number::text
      where exam_id = p_exam_id and release_token is null;
    update public.exams set status = 'released', last_error = null where id = p_exam_id;
  end if;

  select jsonb_object_agg(centre_number, release_token) into saved_tokens
    from public.centre_packages where exam_id = p_exam_id;
  return saved_tokens;
end;
$$;

revoke all on all functions in schema ghost_paper_private from public, anon;
revoke all on function public.request_generation(uuid, uuid, bigint),
  public.request_seal(uuid, uuid, timestamptz), public.submit_approval(uuid, uuid, jsonb),
  public.verify_approval(uuid, integer, timestamptz, boolean), public.publish_release(uuid, jsonb)
  from public, anon, authenticated;
grant execute on function public.request_generation(uuid, uuid, bigint),
  public.request_seal(uuid, uuid, timestamptz), public.submit_approval(uuid, uuid, jsonb),
  public.verify_approval(uuid, integer, timestamptz, boolean), public.publish_release(uuid, jsonb)
  to service_role;
