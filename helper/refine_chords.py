"""playalong.cz – kontrola změn akordů proti nahrávce (po časování ve frontě).

Akordy zadal člověk (co nejpřesněji) a worker je dal na doby. Tady se nic znova neanalyzuje:
  1. mřížka dob (sync.beats) je základ – akord zůstává na své době,
  2. celá písnička se změří najednou: když údery v doprovodu (no_vocals) sedí soustavně o kus vedle
     našich dob, posunou se o to všechny akordy stejně (nic se náhodně nerozhází),
  3. jednotlivý akord se pak dorovná na skutečný úder nejvýš o pár desítek ms,
  4. harmonie nic neposouvá, jen kontroluje: když změna akordu jasně sedí o (půl) dobu vedle, nebo akord
     v nahrávce vůbec nezní, akord se označí (sync.check.warn = [[řádek, pos, návrh času | None], …]).

Použití ručně: python helper/refine_chords.py <song_id>   (jen vypíše, nic neukládá)
"""

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

SR = 22050
N = 4096                       # okno pro harmonii (~186 ms)
NF = 1024                      # okno pro úder (~46 ms)
HOP = 256                      # ~11,6 ms
DT = HOP / SR
WIN = 0.4                      # okno „před“ / „po“ změně (s)
GAP = 0.03                     # mezera kolem času změny (náběh úderu)
PEAK = 0.06                    # úder takhle blízko akordu se počítá za „jeho“ úder
LOCAL = 0.03                   # jednotlivý akord se dorovná nejvýš o tolik (po společném posunu)
MIN_MOVE = 0.015               # menší posun nemá smysl
ALT_GAIN = 0.3                 # o kolik musí změna o dobu vedle sedět líp, aby se akord označil
HALF_GAIN = 0.5                # o půl doby vedle (synkopy) – přísněji, jinak plané poplachy

NOTE = {'C': 0, 'C#': 1, 'D': 2, 'D#': 3, 'E': 4, 'F': 5, 'F#': 6, 'G': 7, 'G#': 8, 'A': 9, 'A#': 10, 'B': 11}


def load(path):
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path), '-ac', '1', '-ar', str(SR), '-f', 'f32le', '-'],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def is_minor(q):
    q = q or ''
    return q.startswith('m') and not q.startswith('maj')


def template(root, minor):
    t = np.zeros(12)
    t[root % 12] = 1.0
    t[(root + (3 if minor else 4)) % 12] = 0.45
    t[(root + 7) % 12] = 0.55
    return t / np.linalg.norm(t)


_freqs = np.fft.rfftfreq(N, 1 / SR)
_win = np.hanning(N).astype(np.float32)
_freqsf = np.fft.rfftfreq(NF, 1 / SR)
_winf = np.hanning(NF).astype(np.float32)
_FLUXF = (_freqsf > 80) & (_freqsf < 5000)


def _pc(lo, hi):
    sel = (_freqs > lo) & (_freqs < hi)
    pc = ((np.round(12 * np.log2(_freqs[sel] / 440.0)) + 9) % 12).astype(int)
    return sel, pc


_HARM = _pc(80, 1000)
_BASS = _pc(38, 200)


def _frames(x, centers, n, win):
    idx = centers[:, None] + np.arange(-n // 2, n // 2)[None, :]
    return np.where((idx >= 0) & (idx < len(x)), x[np.clip(idx, 0, len(x) - 1)], 0.0) * win


def features(x, t0, t1):
    """chroma, basová chroma a nárůst energie (úder) pro rámce se středy t0…t1"""
    c0 = max(0, int(t0 / DT))
    centers = np.arange(c0, int(t1 / DT) + 1) * HOP
    mag = np.abs(np.fft.rfft(_frames(x, centers, N, _win), axis=1))

    def chroma(band):
        sel, pc = band
        e = mag[:, sel] ** 2
        c = np.zeros((len(mag), 12))
        for k in range(12):
            c[:, k] = e[:, pc == k].sum(1)
        c = np.sqrt(c)
        return c / (np.linalg.norm(c, axis=1, keepdims=True) + 1e-9)

    # úder: krátké okno, jinak by dlouhé okno „vidělo“ úder už ~0,1 s předem
    lm = np.log1p(100 * np.abs(np.fft.rfft(_frames(x, centers, NF, _winf), axis=1))[:, _FLUXF])
    flux = np.concatenate([[0.0], np.maximum(0, np.diff(lm, axis=0)).sum(1)])
    return c0 * DT, chroma(_HARM), chroma(_BASS), flux


def chord_events(lines, sync):
    ev = []
    for li, (L, S) in enumerate(zip(lines, sync.get('lines') or [])):
        times = {int(p): float(t) for p, t in (S or {}).get('c') or []}
        for ch in L.get('chords') or []:
            t = times.get(int(ch['pos']))
            if t is None:
                continue
            bass = ch.get('bass')
            ev.append({'li': li, 'pos': int(ch['pos']), 't': t, 'root': int(ch['root']), 'minor': is_minor(ch.get('q')),
                       'bass': int(bass) if bass is not None else int(ch['root'])})
    ev.sort(key=lambda e: e['t'])
    return ev


def check(lines, sync, inst_path, x=None):
    """vrátí (nový sync, info). Mění jen časy akordů v sync.lines[].c (text ani akordy ne)."""
    if x is None:
        x = load(inst_path)
    dur = len(x) / SR
    ev = chord_events(lines, sync)
    beats = np.array(sync.get('beats') or [], dtype=float)
    bl = float(np.median(np.diff(beats))) if len(beats) > 2 else 0.5
    rows = []
    for k, e in enumerate(ev):
        prev = ev[k - 1] if k else None
        nxt = ev[k + 1]['t'] if k + 1 < len(ev) else min(dur, e['t'] + 4)
        same = prev is not None and (prev['root'], prev['minor'], prev['bass']) == (e['root'], e['minor'], e['bass'])
        lo = prev['t'] if prev else max(0.0, e['t'] - 2 * bl)
        base, C, B, F = features(x, max(0.0, lo - WIN), min(dur, nxt + WIN))
        fl = F / (np.percentile(F, 95) + 1e-9)

        def ix(t):
            return int(round((t - base) / DT))

        Tn = template(e['root'], e['minor'])
        bn = np.zeros(12)
        bn[e['bass'] % 12] = 1
        Tp, bp = None, np.zeros(12)
        if prev:
            Tp = template(prev['root'], prev['minor'])
            bp[prev['bass'] % 12] = 1

        def harm(t):
            """síla změny předchozí akord → tento v čase t (okna omezená sousedními akordy)"""
            wb = min(WIN, t - prev['t'] - GAP)
            wa = min(WIN, nxt - t - GAP)
            if wb < 0.1 or wa < 0.1:
                return None, None
            i, g = ix(t), int(round(GAP / DT))
            bef = slice(max(0, i - int(wb / DT)), max(1, i - g))
            aft = slice(i + g, min(len(C), i + int(wa / DT)))
            Cb, Ca, Bb, Ba = C[bef].mean(0), C[aft].mean(0), B[bef].mean(0), B[aft].mean(0)
            h = (Ca @ Tn - Cb @ Tn) + (Cb @ Tp - Ca @ Tp) + 0.5 * ((Ba @ bn - Bb @ bn) + (Bb @ bp - Ba @ bp))
            fit = (Ca @ Tn - Ca @ Tp) + 0.5 * (Ba @ bn - Ba @ bp)
            return float(h), float(fit)

        # nejbližší úder (lokální maximum nárůstu energie) do PEAK od akordu
        i0, r = ix(e['t']), int(round(PEAK / DT))
        pk = [i for i in range(max(1, i0 - r), min(len(fl) - 1, i0 + r + 1))
              if fl[i] >= fl[i - 1] and fl[i] > fl[i + 1] and fl[i] >= 0.3]
        strike = (min(pk, key=lambda i: abs(i - i0)) - i0) * DT if pk else None
        h, fit, alt = None, None, None
        if prev and not same:
            h, fit = harm(e['t'])
            if h is not None:
                # stejná změna o (půl) dobu vedle – jen mezi sousedními akordy
                for d in (-bl, -bl / 2, bl / 2, bl):
                    tt = e['t'] + d
                    if tt <= prev['t'] + 0.15 or tt >= nxt - 0.15:
                        continue
                    ha, _ = harm(tt)
                    if ha is not None:
                        ha -= (HALF_GAIN - ALT_GAIN) if abs(abs(d) - bl) > 1e-6 else 0.0
                        if alt is None or ha > alt[1]:
                            alt = (tt, ha)
        rows.append({**e, 'same': same, 'strike': strike, 'h': h, 'fit': fit, 'alt': alt})

    # společný posun celé písničky: medián odstupu „akord → jeho úder“, jen když je soustavný
    offs = np.array([r['strike'] for r in rows if r['strike'] is not None])
    glob = 0.0
    if len(offs) >= 8:
        med = float(np.median(offs))
        if np.mean(np.abs(offs - med) <= 0.025) >= 0.6 and abs(med) >= MIN_MOVE:
            glob = round(med, 3)

    out = []
    for r in rows:
        loc = 0.0
        if r['strike'] is not None and abs(r['strike'] - glob) <= LOCAL:
            loc = r['strike'] - glob                                  # dorovnat na vlastní úder
        new = round(r['t'] + glob + loc, 3)
        if abs(new - r['t']) < MIN_MOVE:
            new = r['t']
        warn, sug = False, None
        if r['h'] is not None:
            if r['alt'] and r['alt'][1] - r['h'] > ALT_GAIN and r['alt'][1] > 0.3:
                warn, sug = True, round(r['alt'][0] + glob, 3)      # změna sedí o (půl) dobu vedle
            elif r['h'] < 0.05 and r['fit'] < -0.15:
                warn = True                                          # akord tu v nahrávce nezní
        out.append({**r, 'new': new, 'warn': warn, 'sug': sug})

    new_sync = json.loads(json.dumps(sync))
    moved, last = 0, -1.0
    for o in out:
        t = o['new']
        if t <= last + 0.05:                       # pořadí akordů se nesmí prohodit
            t = o['t']
        if t != o['t']:
            moved += 1
            for p in new_sync['lines'][o['li']]['c']:
                if int(p[0]) == o['pos']:
                    p[1] = t
        last = t
    if glob and new_sync.get('beats'):
        # mřížka dob se posune stejně – přicvakávání v editoru pak sedí na údery
        new_sync['beats'] = [round(b + glob, 3) for b in new_sync['beats']]
    # akordy, které člověk odklikl „v pořádku“, se znovu neoznačují; kontrola textu zůstane
    prev = sync.get('check') or {}
    ok = [p for p in (prev.get('ok') or []) if isinstance(p, list) and len(p) >= 2]
    oks = {(int(p[0]), int(p[1])) for p in ok}
    warn = [[o['li'], o['pos'], o['sug']] for o in out if o['warn'] and (o['li'], o['pos']) not in oks]
    new_sync['check'] = {**prev, 'v': 1, 'offset': glob, 'moved': moved, 'warn': warn, 'ok': ok}
    shifts = [abs(o['new'] - o['t']) for o in out if o['new'] != o['t']]
    info = {'chords': len(out), 'offsetMs': round(glob * 1000), 'moved': moved, 'warn': len(warn),
            'avgShiftMs': round(1000 * float(np.mean(shifts))) if shifts else 0, 'detail': out}
    return new_sync, info


def main():
    """jen výpis (nic neukládá) – hotové songy se nemění"""
    sid = sys.argv[1]
    from queue_worker import Queue
    data = Queue(None).rest('GET', 'songs?id=eq.%s&select=data' % sid)[0]['data']
    stems = Path(__file__).parent / 'tmp' / 'stems' / sid / 'no_vocals.mp3'
    new, info = check(data['lines'], data['sync'], stems)
    names = {v: k for k, v in NOTE.items()}

    def f(v):
        return '   -  ' if v is None else '%6.2f' % v

    for o in info['detail']:
        nm = names[o['root'] % 12] + ('m' if o['minor'] else '')
        mv = '%+5.0f ms' % (1000 * (o['new'] - o['t'])) if o['new'] != o['t'] else '        '
        st = '   -' if o['strike'] is None else '%+4.0f' % (1000 * o['strike'])
        flag = ('  !!' + (' -> %.2f s' % o['sug'] if o['sug'] else ' nezni')) if o['warn'] else ''
        print('r.%3d %-4s %7.2f s %s  uder %s ms  zmena %s  sedi %s%s' % (o['li'], nm, o['t'], mv, st, f(o['h']), f(o['fit']), flag))
    print({k: v for k, v in info.items() if k != 'detail'})


if __name__ == '__main__':
    main()
