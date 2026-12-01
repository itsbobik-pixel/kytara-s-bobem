-- =========================================================
--  playalong.cz – databáze (Supabase / Postgres)
--  Spusť celé v Supabase: SQL Editor → New query → Run.
--
--  Pravidla:
--    • veřejné songy čte kdokoli (i nepřihlášený)
--    • přidávat smí jen přihlášený, song patří tomu, kdo ho přidal
--    • upravit / smazat smí autor nebo admin
--    • song „jen pro mě“ (is_public = false) vidí jen autor a admin
-- =========================================================

create table if not exists public.songs (
  id          text primary key check (id ~ '^[A-Za-z0-9]{1,40}$'),
  owner       uuid not null default auth.uid() references auth.users (id) on delete cascade,
  author_name text not null default '' check (char_length(author_name) <= 60),
  title       text not null default '' check (char_length(title) <= 200),
  artist      text not null default '' check (char_length(artist) <= 200),
  data        jsonb not null,                       -- tónina, kapo, řádky, akordy
  is_public   boolean not null default true,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  constraint songs_data_size check (pg_column_size(data) < 200000)
);

create index if not exists songs_updated_idx on public.songs (updated_at desc);

create table if not exists public.admins (
  user_id uuid primary key references auth.users (id) on delete cascade
);

-- je přihlášený uživatel admin?
create or replace function public.is_admin()
returns boolean
language sql stable security definer
set search_path = public
as $$
  select exists (select 1 from public.admins where user_id = auth.uid());
$$;

-- updated_at se nastavuje sám
create or replace function public.touch_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at := now();
  return new;
end $$;

drop trigger if exists songs_touch on public.songs;
create trigger songs_touch before update on public.songs
  for each row execute function public.touch_updated_at();

-- vlastníka songu nejde změnit (ani adminem)
create or replace function public.keep_owner()
returns trigger language plpgsql as $$
begin
  new.owner := old.owner;
  new.id := old.id;
  return new;
end $$;

drop trigger if exists songs_keep_owner on public.songs;
create trigger songs_keep_owner before update on public.songs
  for each row execute function public.keep_owner();

-- ---------- Row Level Security ----------
alter table public.songs  enable row level security;
alter table public.admins enable row level security;

drop policy if exists "songs: číst veřejné a svoje" on public.songs;
create policy "songs: číst veřejné a svoje" on public.songs
  for select using (is_public or owner = auth.uid() or public.is_admin());

drop policy if exists "songs: přidat jako já" on public.songs;
create policy "songs: přidat jako já" on public.songs
  for insert to authenticated with check (owner = auth.uid());

drop policy if exists "songs: upravit svoje nebo admin" on public.songs;
create policy "songs: upravit svoje nebo admin" on public.songs
  for update to authenticated
  using (owner = auth.uid() or public.is_admin())
  with check (owner = auth.uid() or public.is_admin());

drop policy if exists "songs: smazat svoje nebo admin" on public.songs;
create policy "songs: smazat svoje nebo admin" on public.songs
  for delete to authenticated
  using (owner = auth.uid() or public.is_admin());

drop policy if exists "admins: vidím jen sebe" on public.admins;
create policy "admins: vidím jen sebe" on public.admins
  for select to authenticated using (user_id = auth.uid());
-- do tabulky admins se zapisuje jen ručně v SQL Editoru (viz README)

grant select on public.songs to anon, authenticated;
grant insert, update, delete on public.songs to authenticated;
grant select on public.admins to authenticated;
grant execute on function public.is_admin() to anon, authenticated;

-- ---------- Schvalování (přidáno později) ----------
--  • nové songy od ostatních vidí jen autor a admin, dokud je admin neschválí
--  • upravit/smazat: admin vždy, autor jen svůj neschválený song
--  • schválit smí jen admin (hlídá trigger), song od admina je schválený hned
alter table public.songs add column if not exists approved boolean not null default false;

create or replace function public.guard_approved()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  if public.is_admin() then
    if tg_op = 'INSERT' then new.approved := false; end if;   -- i song od admina jde nejdřív do továrny
  else
    if tg_op = 'INSERT' then new.approved := false; else new.approved := old.approved; end if;
  end if;
  return new;
end $$;

drop trigger if exists songs_guard_approved on public.songs;
create trigger songs_guard_approved before insert or update on public.songs
  for each row execute function public.guard_approved();

drop policy if exists "songs: číst veřejné a svoje" on public.songs;
create policy "songs: číst veřejné a svoje" on public.songs
  for select using ((is_public and approved) or owner = auth.uid() or public.is_admin());

drop policy if exists "songs: upravit svoje nebo admin" on public.songs;
create policy "songs: upravit svoje nebo admin" on public.songs
  for update to authenticated
  using (public.is_admin() or (owner = auth.uid() and not approved))
  with check (public.is_admin() or (owner = auth.uid() and not approved));

drop policy if exists "songs: smazat svoje nebo admin" on public.songs;
create policy "songs: smazat svoje nebo admin" on public.songs
  for delete to authenticated
  using (public.is_admin() or (owner = auth.uid() and not approved));

-- ---------- Fronta automatických časů (26. 11. 2026) ----------
--  • web vloží úlohu (song + YouTube id), pomocník u admina ji zpracuje přes service role a RunPod (worker/)
create table if not exists public.jobs (
  id          uuid primary key default gen_random_uuid(),
  song_id     text not null references public.songs (id) on delete cascade,
  yt          text not null check (yt ~ '^[A-Za-z0-9_-]{11}$'),
  status      text not null default 'queued' check (status in ('queued', 'working', 'done', 'error')),
  created_by  uuid default auth.uid() references auth.users (id) on delete set null,
  error       text,
  stats       jsonb,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);
create unique index if not exists jobs_one_active_per_song on public.jobs (song_id) where status in ('queued', 'working');
create index if not exists jobs_status_idx on public.jobs (status, created_at);
alter table public.jobs enable row level security;
create policy "jobs: číst" on public.jobs for select to anon, authenticated
using (created_by = auth.uid() or public.is_admin() or exists (select 1 from public.songs s where s.id = song_id));
create policy "jobs: přidat" on public.jobs for insert to authenticated
with check (
  created_by = auth.uid() and status = 'queued' and error is null and stats is null
  and exists (select 1 from public.songs s where s.id = song_id and (s.owner = auth.uid() or public.is_admin()))
);
create policy "jobs: admin upravit" on public.jobs for update to authenticated using (public.is_admin()) with check (public.is_admin());
create policy "jobs: admin smazat" on public.jobs for delete to authenticated using (public.is_admin());
-- soukromý bucket (jen service role)
insert into storage.buckets (id, name, public, file_size_limit) values ('jobs', 'jobs', false, 50000000) on conflict (id) do nothing;
grant select on public.jobs to anon, authenticated;
grant insert (song_id, yt) on public.jobs to authenticated;
grant update, delete on public.jobs to authenticated;
grant all on public.jobs to service_role;
grant select, update on public.songs to service_role;
grant insert on public.songs to service_role;
grant select on public.admins to service_role;

-- ---------- playlisty (28. 11. 2026): každý přihlášený (ne host) vidí a mění jen svoje ----------
create table if not exists public.playlists (
  id uuid primary key default gen_random_uuid(),
  owner uuid not null default auth.uid() references auth.users(id) on delete cascade,
  name text not null check (char_length(name) between 1 and 80),
  songs text[] not null default '{}' check (cardinality(songs) <= 500),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists playlists_owner_idx on public.playlists(owner);
alter table public.playlists enable row level security;
create policy playlists_own on public.playlists for all to authenticated
  using (owner = (select auth.uid()) and not coalesce(((select auth.jwt())->>'is_anonymous')::boolean, false))
  with check (owner = (select auth.uid()) and not coalesce(((select auth.jwt())->>'is_anonymous')::boolean, false));
grant select, insert, update, delete on public.playlists to authenticated;
create trigger playlists_touch before update on public.playlists for each row execute function public.touch_updated_at();

-- ---------- oblíbené (kvůli „Nejoblíbenější“; kdo co označil vidí jen on sám) ----------
create table if not exists public.favorites (
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  song_id text not null references public.songs(id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (user_id, song_id)
);
alter table public.favorites enable row level security;
create policy favorites_own on public.favorites for all to authenticated
  using (user_id = (select auth.uid()) and not coalesce(((select auth.jwt()) ->> 'is_anonymous')::boolean, false))
  with check (user_id = (select auth.uid()) and not coalesce(((select auth.jwt()) ->> 'is_anonymous')::boolean, false));
grant select, insert, delete on public.favorites to authenticated;

-- počty pro panel „Nejoblíbenější“ (jen veřejné a schválené songy, bez jmen)
create or replace function public.top_favorites(lim int default 10)
returns table(song_id text, n bigint) language sql stable security definer set search_path = public as $$
  select f.song_id, count(*) as n
  from public.favorites f join public.songs s on s.id = f.song_id
  where s.is_public and s.approved
  group by f.song_id
  order by n desc, max(f.created_at) desc
  limit least(greatest(lim, 1), 50);
$$;
grant execute on function public.top_favorites(int) to anon, authenticated;

-- ---------- žádosti o Play Along (přihlášený chce časy k písničce; admin je vidí v továrně) ----------
create table if not exists public.along_requests (
  song_id text not null references public.songs(id) on delete cascade,
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  yt text,
  created_at timestamptz not null default now(),
  primary key (song_id, user_id)
);
alter table public.along_requests enable row level security;
create policy "along_requests: přidat" on public.along_requests for insert to authenticated
  with check (user_id = (select auth.uid())
    and not coalesce(((select auth.jwt()) ->> 'is_anonymous')::boolean, false)
    and (yt is null or yt ~ '^[A-Za-z0-9_-]{11}$')
    and exists (select 1 from public.songs s where s.id = song_id));
create policy "along_requests: číst" on public.along_requests for select to authenticated
  using (user_id = (select auth.uid()) or (select public.is_admin()));
create policy "along_requests: smazat" on public.along_requests for delete to authenticated
  using (user_id = (select auth.uid()) or (select public.is_admin()));
grant select, insert, delete on public.along_requests to authenticated;

-- fronta automatických časů jen pro admina; přidat song jen s opravdovým účtem (ne anonymní host)
drop policy "jobs: přidat" on public.jobs;
create policy "jobs: přidat" on public.jobs for insert to authenticated
  with check (created_by = auth.uid() and status = 'queued' and error is null and stats is null and is_admin()
    and exists (select 1 from public.songs s where s.id = jobs.song_id));
drop policy "songs: přidat jako já" on public.songs;
create policy "songs: přidat jako já" on public.songs for insert to authenticated
  with check (owner = auth.uid() and not coalesce((auth.jwt() ->> 'is_anonymous')::boolean, false));

-- ---------- žádosti o novou písničku (přihlášený napíše interpreta a název; admin je vidí v továrně) ----------
create table public.song_requests (
  id bigint generated always as identity primary key,
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  artist text not null check (char_length(artist) between 1 and 120),
  title text not null check (char_length(title) between 1 and 160),
  yt text check (yt is null or yt ~ '^[A-Za-z0-9_-]{11}$'),
  created_at timestamptz not null default now()
);
alter table public.song_requests enable row level security;
create policy "song_requests: přidat" on public.song_requests for insert to authenticated
  with check (user_id = (select auth.uid()) and not coalesce(((select auth.jwt()) ->> 'is_anonymous')::boolean, false));
create policy "song_requests: číst" on public.song_requests for select to authenticated
  using (user_id = (select auth.uid()) or (select public.is_admin()));
create policy "song_requests: smazat" on public.song_requests for delete to authenticated
  using ((select public.is_admin()));
grant select, insert (artist, title, yt), delete on public.song_requests to authenticated;

-- přidávat písničky smí jen admin (ostatní o ně žádají přes song_requests)
drop policy "songs: přidat jako já" on public.songs;
create policy "songs: přidat jako já" on public.songs for insert to authenticated
  with check (owner = (select auth.uid()) and (select public.is_admin()));

-- ---------- e-mail žadatelům, když je písnička zveřejněná (Resend přes pg_net, klíč ve Vaultu 'resend_api_key') ----------
create extension if not exists pg_net;
create extension if not exists unaccent with schema extensions;
alter table public.song_requests add column if not exists song_id text references public.songs(id) on delete set null;
alter table public.song_requests add column if not exists notified_at timestamptz;
-- funkce public.norm_name(text), public.notify_song_requests() a trigger songs_notify_requests
-- (after insert or update of approved, is_public on songs) – celé znění v migraci song_request_email
-- kdo o song požádal (vyplní trigger song_requests_requester z auth.users: přezdívka + e-mail; vidí jen admin a žadatel)
alter table public.song_requests add column if not exists requester_name text;
alter table public.song_requests add column if not exists requester_email text;

-- =========================================================
--  Počítadlo návštěv (30. 11. 2026) – bez cookies, IP se neukládá,
--  jen denní otisk md5(IP | prohlížeč | den | tajná sůl). Admin se nepočítá.
-- =========================================================
create table if not exists public.visit_salt (id int primary key default 1 check (id = 1), salt text not null);
insert into public.visit_salt (salt) values (encode(gen_random_bytes(24), 'hex')) on conflict do nothing;
alter table public.visit_salt enable row level security;
revoke all on public.visit_salt from anon, authenticated;

create table if not exists public.visits (
  id bigserial primary key,
  at timestamptz not null default now(),
  day date not null default (now() at time zone 'Europe/Prague')::date,
  visitor text not null,
  view text not null,
  song_id text,
  ref text,
  country text,
  mobile boolean not null default false
);
create index if not exists visits_day on public.visits (day);
alter table public.visits enable row level security;
revoke all on public.visits from anon, authenticated;

create or replace function public.log_visit(p_view text, p_song text default null, p_ref text default null)
returns void language plpgsql security definer set search_path = public as $$
declare
  hdr json := coalesce(nullif(current_setting('request.headers', true), '')::json, '{}'::json);
  ip text := coalesce(hdr->>'cf-connecting-ip', split_part(hdr->>'x-forwarded-for', ',', 1), '');
  ua text := coalesce(hdr->>'user-agent', '');
  d date := (now() at time zone 'Europe/Prague')::date;
  v text;
begin
  if public.is_admin() then return; end if;
  if ua ~* '(bot|crawl|spider|slurp|headless|lighthouse|preview|python|curl|wget)' then return; end if;
  v := left(md5(ip || '|' || ua || '|' || d::text || '|' || (select salt from public.visit_salt)), 16);
  if (select count(*) from public.visits where day = d and visitor = v) >= 300 then return; end if;
  insert into public.visits (day, visitor, view, song_id, ref, country, mobile)
  values (d, v, left(coalesce(p_view, '?'), 20), left(p_song, 40), left(p_ref, 120), left(hdr->>'cf-ipcountry', 2),
          ua ~* '(mobile|android|iphone|ipad)');
end $$;
revoke all on function public.log_visit(text, text, text) from public;
grant execute on function public.log_visit(text, text, text) to anon, authenticated;

-- přehled pro admina (Továrna → 📊 Návštěvy)
create or replace function public.visit_stats(p_days int default 30)
returns json language plpgsql security definer set search_path = public as $$
declare since date := (now() at time zone 'Europe/Prague')::date - (greatest(1, least(p_days, 365)) - 1);
begin
  if not public.is_admin() then raise exception 'jen admin'; end if;
  return json_build_object(
    'days', (select coalesce(json_agg(x order by x.day), '[]') from (
       select day, count(distinct visitor) visitors, count(*) views, count(distinct visitor) filter (where mobile) mobile
       from visits where day >= since group by day) x),
    'total', (select count(distinct visitor || day::text) from visits where day >= since),
    'songs', (select coalesce(json_agg(x), '[]') from (
       select v.song_id, s.artist, s.title, count(distinct v.visitor || v.day::text) visitors,
              count(*) filter (where v.view = 'along') along, count(*) filter (where v.view = 'lyrics') lyrics, count(*) filter (where v.view = 'play') play
       from visits v left join songs s on s.id = v.song_id
       where v.day >= since and v.song_id is not null group by v.song_id, s.artist, s.title order by 4 desc, 5 desc limit 15) x),
    'refs', (select coalesce(json_agg(x), '[]') from (
       select ref, count(distinct visitor || day::text) visitors from visits where day >= since and ref is not null and ref <> ''
       group by ref order by 2 desc limit 10) x),
    'countries', (select coalesce(json_agg(x), '[]') from (
       select coalesce(country, '?') country, count(distinct visitor || day::text) visitors from visits where day >= since
       group by 1 order by 2 desc limit 8) x));
end $$;
revoke all on function public.visit_stats(int) from public;
grant execute on function public.visit_stats(int) to authenticated;

-- ---------- přidávání songů pro přihlášené (1. 12. 2026) ----------
drop policy if exists "songs: přidat jako já" on public.songs;
create policy "songs: přidat jako já" on public.songs for insert to authenticated
  with check (owner = (select auth.uid())
    and ((select is_admin()) or not coalesce(((select auth.jwt()) ->> 'is_anonymous')::boolean, false)));

create or replace function public.songs_limits() returns trigger
language plpgsql security definer set search_path = public as $$
declare n int;
begin
  if public.is_admin() or coalesce(auth.role(), '') = 'service_role' or new.owner is null then return new; end if;
  if pg_column_size(new.data) > 300000 then
    raise exception 'Song je moc velký.' using errcode = 'P0001';
  end if;
  if tg_op = 'INSERT' then
    select count(*) into n from songs where owner = new.owner and created_at > now() - interval '24 hours';
    if n >= 10 then raise exception 'Za den můžeš přidat nejvýš 10 songů.' using errcode = 'P0001'; end if;
    select count(*) into n from songs where owner = new.owner and not approved;
    if n >= 30 then raise exception 'Máš 30 songů, které čekají na schválení. Počkej, až je admin projde.' using errcode = 'P0001'; end if;
  end if;
  return new;
end $$;
drop trigger if exists songs_limits on public.songs;
create trigger songs_limits before insert or update on public.songs for each row execute function public.songs_limits();

drop policy if exists "jobs: přidat" on public.jobs;
create policy "jobs: přidat" on public.jobs for insert to authenticated
  with check (created_by = (select auth.uid()) and status = 'queued' and error is null and stats is null
    and ((select is_admin()) or (
      not coalesce(((select auth.jwt()) ->> 'is_anonymous')::boolean, false)
      and exists (select 1 from songs s where s.id = jobs.song_id and s.owner = (select auth.uid()) and not s.approved))));
grant insert (kind) on public.jobs to authenticated;

create or replace function public.jobs_limits() returns trigger
language plpgsql security definer set search_path = public as $$
declare n int;
begin
  if public.is_admin() then return new; end if;
  select count(*) into n from jobs where created_by = new.created_by and kind = new.kind and created_at > now() - interval '24 hours';
  if new.kind = 'full' and n >= 5 then
    raise exception 'Za den můžeš nechat připravit nejvýš 5 Play Alongů.' using errcode = 'P0001';
  end if;
  if new.kind = 'chords' and n >= 30 then
    raise exception 'Za den můžeš nechat zkontrolovat nejvýš 30 písniček.' using errcode = 'P0001';
  end if;
  return new;
end $$;
drop trigger if exists jobs_limits on public.jobs;
create trigger jobs_limits before insert on public.jobs for each row execute function public.jobs_limits();

-- AI převod textu (Edge Function format-song): počítadlo, limit 30 / 24 h
create table if not exists public.ai_calls (
  id bigint generated always as identity primary key,
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  created_at timestamptz not null default now()
);
create index if not exists ai_calls_user_idx on public.ai_calls (user_id, created_at);
alter table public.ai_calls enable row level security;
create policy "ai_calls: přidat" on public.ai_calls for insert to authenticated with check (user_id = (select auth.uid()));
create policy "ai_calls: číst" on public.ai_calls for select to authenticated using (user_id = (select auth.uid()) or (select is_admin()));
grant select, insert on public.ai_calls to authenticated;

-- ===== přidávání songů zase jen admin (1. 12. 2026, Bob: „zatím nepoužitelné“) =====
alter policy "songs: přidat jako já" on public.songs
  with check (owner = (select auth.uid()) and (select is_admin()));
alter policy "jobs: přidat" on public.jobs
  with check (created_by = (select auth.uid()) and status = 'queued' and error is null and stats is null and (select is_admin()));
