"""playalong.cz – uspořádání textu podle nahrávky.

Když text přijde „jako jeden odstavec“ (např. export přepisu z ElevenLabs / titulky SRT), rozdělí ho
na verše podle časů slov (sync.lines[].w z workeru) a pozná refrén (opakující se řádky).
  1. pryč s balastem z titulků: časy „00:00:01,000 --> 00:00:04,000“, čísla titulků, [Speaker 1], WEBVTT,
  2. dlouhé řádky rozdělí: dynamické programování přes slova – zlom je lepší v pauze zpěvu, na hranici taktu
     (z sync.beats, fáze taktu se zkusí všechny) a když má verš rozumnou délku (cca 15–55 znaků),
  3. když song nemá štítky částí: opakující se řádky (≥ 2 za sebou) = Refrén, ostatní Sloka.
Časy slov, akordy i jejich časy se jen přepočítají do nových řádků – časování se nemusí pouštět znovu.

Použití (ruční):  python helper/organize_text.py <song_id>          → jen ukáže, co by udělal (čísla)
                  python helper/organize_text.py <song_id> --save   → záloha do helper/tmp/zalohy + uložení
Automaticky to volá fronta (queue_worker.py) po vytvoření časů, když needs_organize() řekne ano.
"""
import bisect
import difflib
import json
import re
import sys
import time
import unicodedata

LONG = 90            # řádek delší než tohle = text není rozdělený na verše
KEEP = 70            # kratší řádky se nedělí

JUNK = re.compile(
    r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}"   # časy titulků SRT/VTT
    r"|\[\s*(?:speaker|mluvčí|mluvci|řečník|recnik)[^\]]*\]"                    # [Speaker 1]
    r"|\(\s*(?:speaker|mluvčí|mluvci)[^)]*\)"
    r"|^\s*WEBVTT\b.*$"
    r"|^\s*\d{1,4}\s*$",                                                      # číslo titulku
    re.I)


def needs_organize(lines):
    return any(len(l.get('text') or '') > LONG or JUNK.search(l.get('text') or '') for l in lines)


# ---------------------------------------------------------------- 1. balast pryč
def _strip_junk(lines, slines):
    out_l, out_s, dropped = [], [], 0
    for l, s in zip(lines, slines):
        t = l.get('text') or ''
        spans = [m.span() for m in JUNK.finditer(t)]
        if not spans:
            out_l.append(l); out_s.append(s); continue
        rest = ''.join(t[a:b] for a, b in zip([0] + [e for _, e in spans], [b for b, _ in spans] + [len(t)]))
        if not rest.strip():
            dropped += 1
            if l.get('chords'):          # řádek jen s balastem, ale s akordy → nechat jako řádek bez textu
                out_l.append({**l, 'text': ''}); out_s.append({**s, 'w': []})
            continue
        # vystřihnout balast, posunout pozice (akord uvnitř balastu skočí na jeho začátek)
        def remap(p, snap=False):
            d = 0
            for a, b in spans:
                if p >= b: d += b - a
                elif p >= a: return (a - d) if snap else None
            return p - d
        nl = dict(l, text=rest)
        nl['chords'] = [dict(c, pos=remap(c['pos'], True) if c['pos'] >= 0 else c['pos']) for c in l.get('chords') or []]
        ns = dict(s)
        ns['w'] = [[remap(w[0])] + list(w[1:]) for w in s.get('w') or [] if remap(w[0]) is not None]
        if 'c' in s:
            ns['c'] = [[remap(c[0], True) if c[0] >= 0 else c[0]] + list(c[1:]) for c in s['c']]
        out_l.append(nl); out_s.append(ns)
    return out_l, out_s, dropped


# ---------------------------------------------------------------- 2. rozdělení na verše
def _beat_fn(beats):
    if not beats or len(beats) < 8:
        return None
    per = (beats[-1] - beats[0]) / (len(beats) - 1)

    def B(t):
        if t <= beats[0]: return (t - beats[0]) / per
        if t >= beats[-1]: return len(beats) - 1 + (t - beats[-1]) / per
        i = bisect.bisect_right(beats, t) - 1
        return i + (t - beats[i]) / (beats[i + 1] - beats[i])
    return B


def _split_points(text, words, B, phase):
    """words = [[pos,len,start,end],...] seřazené podle pos. Vrátí indexy slov, kterými začínají nové verše (bez 0)."""
    n = len(words)
    INF = 1e18
    best = [INF] * (n + 1); prev = [0] * (n + 1); best[0] = 0.0
    starts = [w[2] for w in words]; ends = [w[3] for w in words]
    for j in range(1, n + 1):                       # verš = slova i..j-1
        for i in range(max(0, j - 30), j):
            if best[i] >= INF: continue
            L = words[j - 1][0] + words[j - 1][1] - words[i][0]
            if L > 95: continue
            c = 0.5
            c += (3 + (15 - L) / 5) if L < 15 else (((L - 55) / 10) ** 2 if L > 55 else 0)
            if j < n:                                # zlom za j-1: čím delší pauza, tím líp
                c -= min(max(starts[j] - ends[j - 1], 0), 1.5) * 3
            c += 2 * sum(1 for k in range(i + 1, j) if starts[k] - ends[k - 1] > 0.7)   # velká pauza uvnitř verše
            if B:
                a = B((ends[i - 1] + starts[i]) / 2 if i else starts[i])
                e = B((ends[j - 1] + starts[j]) / 2 if j < n else ends[j - 1])
                span = e - a
                c += 0.8 * min(abs(span - 4), abs(span - 8) + 0.5, abs(span - 2) + 0.8)
                if phase is not None:
                    d = (a - phase) % 4
                    c += 1.0 * min(d, 4 - d)
            v = best[i] + c
            if v < best[j]:
                best[j] = v; prev[j] = i
    cut, j = [], n
    while j > 0:
        cut.append(prev[j]); j = prev[j]
    return sorted(x for x in cut if x > 0), best[n]


def organize(lines, sync):
    """Vrátí (nové lines, nový sync, info). Původní objekty nemění."""
    lines = json.loads(json.dumps(lines)); sync = json.loads(json.dumps(sync))
    sl = sync.get('lines') or []
    sl = sl + [{'w': []} for _ in range(len(lines) - len(sl))]
    lines, sl, junk = _strip_junk(lines, sl)
    B = _beat_fn(sync.get('beats') or [])
    had_sections = any(l.get('section') for l in lines)

    # fáze taktu: ta, při které vyjde nejlevnější rozdělení všech dlouhých řádků
    long_idx = [k for k, l in enumerate(lines) if len(l.get('text') or '') > KEEP and len(sl[k].get('w') or []) > 2]
    phase = None
    if B and long_idx:
        tot = {}
        for ph in (0, 1, 2, 3):
            tot[ph] = sum(_split_points(lines[k]['text'], sorted(sl[k]['w']), B, ph)[1] for k in long_idx)
        phase = min(tot, key=tot.get)

    out_l, out_s, src = [], [], []
    for k, (l, s) in enumerate(zip(lines, sl)):
        t = l.get('text') or ''
        if not t.strip() and not l.get('chords'):
            continue                                   # prázdné oddělovací řádky – části se označí štítky
        ws = sorted(s.get('w') or [])
        if k not in long_idx:
            out_l.append(l); out_s.append(s); src.append(k); continue
        cuts, _ = _split_points(t, ws, B, phase)
        offs = [0] + [ws[c][0] for c in cuts] + [len(t) + 1]
        for p in range(len(offs) - 1):
            a, b = offs[p], offs[p + 1]
            first, last = p == 0, p == len(offs) - 2
            inside = lambda q: (a <= q < b) or (first and q < 0) or (last and q >= b - 1)
            nl = {**l, 'text': (t[a:] if last else t[a:b]).rstrip(),
                  'section': l.get('section') if first else None,
                  'chords': [dict(c, pos=c['pos'] - a if c['pos'] >= 0 else c['pos']) for c in l.get('chords') or [] if inside(c['pos'])]}
            ns = {**s, 'w': [[w[0] - a] + list(w[1:]) for w in ws if a <= w[0] < b]}
            if 'c' in s:
                ns['c'] = [[c[0] - a if c[0] >= 0 else c[0]] + list(c[1:]) for c in s['c'] if inside(c[0])]
            out_l.append(nl); out_s.append(ns); src.append(k)

    # 3. části: opakující se řádky = refrén
    nref = nverse = 0
    if not had_sections and out_l:
        norm = [' '.join(re.sub(r'[^\w\s]', ' ', unicodedata.normalize('NFC', (l.get('text') or '').lower())).split())
                for l in out_l]
        rep = [False] * len(norm)
        for i, a in enumerate(norm):
            if len(a) < 8: continue
            for j2, b in enumerate(norm):
                if abs(i - j2) >= 2 and len(b) >= 8 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.75:
                    rep[i] = True; break
        # osamocený opakovaný řádek se nepočítá (refrén = aspoň 2 řádky za sebou)
        runs, i = [], 0
        while i < len(rep):
            j2 = i
            while j2 < len(rep) and rep[j2] == rep[i]: j2 += 1
            runs.append((i, j2, rep[i] and j2 - i >= 2)); i = j2
        prev_kind = None
        for a, b, ch in runs:
            kind = 'chorus' if ch else 'verse'
            if kind != prev_kind:
                out_l[a]['section'] = kind
                nref += kind == 'chorus'; nverse += kind == 'verse'
            prev_kind = kind
    sync['lines'] = out_s
    info = {'before': len(lines) + junk, 'after': len(out_l), 'junk': junk, 'phase': phase,
            'refrain': nref, 'verse': nverse, 'maxLen': max((len(l.get('text') or '') for l in out_l), default=0),
            'avgLen': round(sum(len(l.get('text') or '') for l in out_l) / max(len(out_l), 1), 1)}
    return out_l, sync, info


# ---------------------------------------------------------------- 4. části z nahrávky (SongFormer)
SF_MAP = {'intro': 'intro', 'verse': 'verse', 'pre-chorus': 'pre', 'chorus': 'chorus', 'bridge': 'bridge',
          'inst': 'inter', 'outro': 'outro'}


def _norm_lines(lines):
    return [' '.join(re.sub(r'[^\w\s]', ' ', unicodedata.normalize('NFC', (l.get('text') or '').lower())).split())
            for l in lines]


def _similar(a, b):
    return len(a) >= 8 and len(b) >= 8 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.75


def apply_parts(lines, sync):
    """Štítky částí podle sync.parts ze SongFormeru (hranice z hudby) + kontrola textem:
    blok bez zpěvu = intro / mezihra / outro podle polohy, opakující se text = refrén,
    refrén bez opakování = sloka, bridge hned před slokou = sloka. Vrátí (nové lines, info)."""
    parts = [p for p in (sync.get('parts') or []) if p[0] != 'silence']
    if not parts:
        return lines, None
    lines = json.loads(json.dumps(lines))
    sl = (sync.get('lines') or []) + [{}] * len(lines)
    times, sung, last = [], [], 0.0
    for i, l in enumerate(lines):
        s = sl[i] or {}
        ts = [w[2] for w in s.get('w') or []] + [c[1] for c in s.get('c') or []]
        last = min(ts) if ts else last
        times.append(last)
        sung.append(bool((l.get('text') or '').strip() and s.get('w')))
    if not any(sung):
        return lines, None
    first, lastsung = sung.index(True), len(sung) - 1 - sung[::-1].index(True)
    def part_of(t):
        t += 0.5
        for k, (lab, a, b) in enumerate(parts):
            if t < b: return k
        return len(parts) - 1
    pidx = [part_of(t) for t in times]
    norm = _norm_lines(lines)
    blocks, i = [], 0
    while i < len(lines):
        j = i
        while j < len(lines) and pidx[j] == pidx[i]: j += 1
        blocks.append([i, j, parts[pidx[i]][0]]); i = j
    # opakování textu: řádek se objeví (skoro stejně) i jinde; pro povýšení na refrén se počítá jen
    # shoda s řádky v blocích, které SongFormer označil jako refrén
    chorus_lines = [k for a, e, lab in blocks if lab == 'chorus' for k in range(a, e) if sung[k]]
    rep = [any(abs(k - m) >= 2 and _similar(norm[k], norm[m]) for m in range(len(lines)) if sung[m]) for k in range(len(lines))]
    rep_ch = [any(m != k and _similar(norm[k], norm[m]) for m in chorus_lines) for k in range(len(lines))]
    any_rep = any(r for r, sg in zip(rep, sung) if sg)
    for b in blocks:
        a, e, lab = b
        sg = [k for k in range(a, e) if sung[k]]
        if not sg:
            b[2] = 'intro' if e <= first else 'outro' if a > lastsung else 'inter'
            continue
        lab = SF_MAP.get(lab, 'verse')
        if lab == 'inter': lab = 'verse'
        frac = sum(rep[k] for k in sg) / len(sg)
        if lab in ('verse', 'bridge', 'pre') and sum(rep_ch[k] for k in sg) / len(sg) >= 0.6: lab = 'chorus'
        elif lab == 'chorus' and frac == 0 and any_rep: lab = 'verse'
        b[2] = lab
    for k in range(len(blocks) - 1):
        if blocks[k][2] == 'bridge' and blocks[k + 1][2] == 'verse':
            blocks[k][2] = 'verse'
    prev = None
    for l in lines:
        l['section'] = None
    for a, e, lab in blocks:
        if lab != prev:
            lines[a]['section'] = lab
        prev = lab
    info = [[lab, round(times[a], 1)] for a, e, lab in blocks]
    return lines, info


# ---------------------------------------------------------------- ruční spuštění
def main():
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from queue_worker import Queue, HELPER
    sid = sys.argv[1]
    q = Queue(None)
    row = q.rest('GET', f'songs?id=eq.{sid}&select=*')[0]
    data = row['data']
    if not data.get('sync'):
        sys.exit('Písnička nemá časy – nejdřív Vytvořit Play Along.')
    nl, ns, info = organize(data['lines'], data['sync'])
    print(json.dumps(info, ensure_ascii=False))
    if '--save' in sys.argv:
        bk = HELPER / 'tmp' / 'zalohy' / f'{sid}_pred_usporadanim_{int(time.time())}.json'
        bk.write_text(json.dumps(row, ensure_ascii=False), encoding='utf-8')
        data['lines'] = nl; data['sync'] = ns
        q.rest('PATCH', f'songs?id=eq.{sid}', {'data': data})
        print('uloženo, záloha', bk.name)


if __name__ == '__main__':
    main()
