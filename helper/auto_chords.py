"""playalong.cz – akordy z nahrávky, když v textu žádné nejsou (jen návrh na doladění v továrně).

  1. chroma doprovodu (stopa bez zpěvu z Demucsu) zprůměrovaná po dobách (sync.beats),
  2. tónina (Krumhansl-Kessler) → kandidáti: 24 durových/mollových kvintakordů, diatonické s bonusem,
  3. Viterbi po dobách: změna akordu je levnější na 1. době taktu (fáze taktu se odhadne z prvního průchodu),
     akord musí vydržet aspoň 2 doby,
  (když je nainstalovaný ChordMini – helper/tmp/chordmini + helper/tmp/cm-venv – použije se místo 1.–3. on:
   transformer BTC, 170 akordů, zjednodušeno na dur / moll / 7, začátky přicvaknuté na doby)
  4. akordy do textu: změna nad slovo, které v tu chvíli zazní (přesný čas jde do sync.lines[].c);
     intro / mezihry / outro bez zpěvu = řádky bez textu (po 4 akordech).

Použití (ruční):  python helper/auto_chords.py <song_id>          → vypíše postup akordů po taktech
                  python helper/auto_chords.py <song_id> --save   → záloha + uložení
Automaticky to volá fronta (queue_worker.py), když song po časování nemá žádný akord.
"""
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from interludes import load, chroma, HOP, SR, NAMES  # noqa: E402

MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
DIAT_MAJ = [(0, 0), (2, 1), (4, 1), (5, 0), (7, 0), (9, 1)]        # I ii iii IV V vi
DIAT_MIN = [(0, 1), (3, 0), (5, 1), (7, 1), (7, 0), (8, 0), (10, 0)]  # i III iv v V VI VII


def tmpl(root, minor):
    t = np.zeros(12)
    t[root % 12] = 1.0
    t[(root + (3 if minor else 4)) % 12] = 0.6
    t[(root + 7) % 12] = 0.7
    return t / np.linalg.norm(t)


def key_of(prof):
    best = None
    for r in range(12):
        for minor, P in ((0, MAJ), (1, MIN)):
            c = np.corrcoef(prof, np.roll(P, r))[0, 1]
            if best is None or c > best[0]:
                best = (c, r, minor)
    return best[1], best[2]


def beat_chroma(C, beats, dur):
    edges = list(beats) + [min(dur, beats[-1] + (beats[-1] - beats[-2]))]
    out, en = [], []
    for a, b in zip(edges, edges[1:]):
        i, j = int(a / HOP), max(int(b / HOP), int(a / HOP) + 1)
        seg = C[i:j]
        out.append(seg.mean(0) if len(seg) else np.zeros(12))
    return np.array(out)


def decode(S, phase, meter=4, sw_down=-0.12, sw_off=-0.55):
    """Viterbi po dobách; změna akordu je levnější na 1. době taktu. Akord na 1 dobu se pak sloučí se sousedem."""
    T, K = S.shape
    dp = S[0].copy()
    back = np.zeros((T, K), int)
    eye = np.eye(K, dtype=bool)
    for t in range(1, T):
        sw = sw_down if (t - phase) % meter == 0 else sw_off
        trans = dp[:, None] + np.where(eye, 0.0, sw)
        back[t] = trans.argmax(0)
        dp = trans.max(0) + S[t]
    path = [int(dp.argmax())]
    for t in range(T - 1, 0, -1):
        path.append(int(back[t][path[-1]]))
    path = path[::-1]
    for t in range(1, T - 1):
        if path[t] != path[t - 1] and path[t] != path[t + 1]:
            path[t] = path[t - 1] if S[t, path[t - 1]] >= S[t, path[t + 1]] else path[t + 1]
    return path


def detect(inst_path, beats, dur):
    x = load(inst_path)
    C = chroma(x)
    rms = np.sqrt(np.convolve(x ** 2, np.ones(int(SR * HOP)) / int(SR * HOP), 'same')[::int(SR * HOP)])
    BC = beat_chroma(C, beats, dur)
    root, minor = key_of(BC.sum(0))
    diat = DIAT_MIN if minor else DIAT_MAJ
    cands = [(r, m) for r in range(12) for m in (0, 1)]
    T = np.array([tmpl(r, m) for r, m in cands])
    bonus = np.array([0.06 if ((r - root) % 12, m) in diat else 0.0 for r, m in cands])
    BCn = BC / (np.linalg.norm(BC, axis=1, keepdims=True) + 1e-9)
    S = BCn @ T.T + bonus
    # tichá místa (konec) bez akordu
    loud = np.array([rms[min(int(b / HOP), len(rms) - 1)] for b in beats])
    quiet = loud < 0.08 * np.percentile(loud, 90)
    # fáze taktu: kde se v prvním průchodu nejčastěji mění akord
    p0 = decode(S, 0, sw_down=-0.35, sw_off=-0.35)
    ch = [t for t in range(1, len(p0)) if p0[t] != p0[t - 1]]
    phase = int(np.argmax([sum(1 for t in ch if t % 4 == ph) for ph in range(4)])) if ch else 0
    path = decode(S, phase)
    ev = []
    for t, k in enumerate(path):
        if quiet[t]:
            if ev and ev[-1][1] is not None: ev.append((beats[t], None))
            continue
        if not ev or ev[-1][1] != k:
            ev.append((beats[t], k))
    events = [(round(float(t), 3), cands[k]) for t, k in ev if k is not None]
    fit = float(np.mean([S[t, k] - bonus[k] for t, k in enumerate(path) if not quiet[t]]))
    return {'key': (root, minor), 'phase': phase, 'events': events, 'fit': round(fit, 3),
            'ends': [round(float(t), 3) for t, k in ev if k is None], 'engine': 'chroma'}


def qual(m):
    """kvalita akordu do appky: 0/1 (staré) nebo rovnou text ('', 'm', '7')."""
    return m if isinstance(m, str) else ('m' if m else '')


def chord_name(r, m):
    return NAMES[r] + qual(m)


# ---------------------------------------------------------------- ChordMini (BTC model, 170 akordů) – když je nainstalovaný
CM_DIR = Path(__file__).resolve().parent / 'tmp' / 'chordmini'
CM_PY = Path(__file__).resolve().parent / 'tmp' / 'cm-venv' / 'Scripts' / 'python.exe'
CM_ROOTS = {n: i for i, n in enumerate(['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'])}
CM_ROOTS.update({'Db': 1, 'Eb': 3, 'Gb': 6, 'Ab': 8, 'Bb': 10, 'Cb': 11, 'Fb': 4, 'E#': 5, 'B#': 0})


def chordmini_available():
    return CM_PY.exists() and (CM_DIR / 'checkpoints' / 'btc_model_best.pth').exists()


def cm_label(lab):
    """'C:maj7' → (0, '') ; 'E:min7' → (4, 'm') ; 'N' → None. Zjednodušeno na harmonický podklad (bez barev)."""
    if lab in ('N', 'X') or not lab:
        return None
    root, _, q = lab.partition(':')
    q = q.split('/')[0]
    if root not in CM_ROOTS:
        return None
    if q.startswith('min') or q in ('hdim7',):
        q = 'm'
    elif q == '7':
        q = '7'
    elif q.startswith('dim'):
        q = 'dim'
    else:                                            # maj, maj7, sus2, sus4, maj6, aug … → dur
        q = ''
    return CM_ROOTS[root], q


def chordmini_segments(audio_path):
    """Spustí ChordMini (CPU, ~30 s na píseň) a vrátí [(začátek, konec, (root, q) | None)]."""
    import shutil, subprocess, tempfile
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / 'in'; out = Path(td) / 'out'; src.mkdir()
        shutil.copy(audio_path, src / ('a' + Path(audio_path).suffix))
        subprocess.run([str(CM_PY), 'src/evaluation/test.py', '--model_type', 'BTC',
                        '--checkpoint', 'checkpoints/btc_model_best.pth', '--config', 'config/ChordMini.yaml',
                        '--audio_dir', str(src), '--save_dir', str(out), '--smooth_logits', '--use_overlap',
                        '--use_gaussian', '--kernel_size', '9', '--vote_aggregation', 'logit',
                        '--min_segment_duration', '0.5', '--smooth_predictions'],
                       cwd=str(CM_DIR), check=True, capture_output=True, timeout=900,
                       env={k: v for k, v in os.environ.items()
                            if k not in ('__PYVENV_LAUNCHER__', 'PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV')})
        segs = []
        for ln in (out / 'a.lab').read_text(encoding='utf-8').splitlines():
            p = ln.split()
            if len(p) >= 3:
                segs.append((float(p[0]), float(p[1]), cm_label(p[2])))
        return segs


def detect_cm(inst_path, beats, dur):
    """Akordy z ChordMini, začátky přicvaknuté na doby, akord kratší než 1 doba se sloučí."""
    segs = chordmini_segments(inst_path)
    beat = float(np.median(np.diff(beats)))
    tail = max([b for a, b, c in segs] + [dur])     # doby prodloužit až do konce (outro za poslední nalezenou dobou)
    extra = [beats[-1] + beat * k for k in range(1, int((tail - beats[-1]) / beat) + 2)]
    bt = np.array(list(beats) + extra)

    def build(phase=None):
        ev = []                                      # (index doby, akord|None)
        for a, b, c in segs:
            i = int(np.argmin(np.abs(bt - a)))
            if phase is not None:                    # radši na 1. / 3. dobu taktu, když je blízko
                strong = [j for j in (i - 1, i, i + 1) if 0 <= j < len(bt) and (j - phase) % 2 == 0]
                j = min(strong, key=lambda j: abs(bt[j] - a)) if strong else i
                if abs(bt[j] - a) < 0.75 * beat:
                    i = j
            if ev and ev[-1][0] == i:
                ev[-1] = (i, c)                      # dva začátky na stejné době → platí pozdější
            elif not ev or ev[-1][1] != c:
                ev.append((i, c))
        out = []
        for k, (i, c) in enumerate(ev):              # krátké (< 1 doba) pryč
            nxt = ev[k + 1][0] if k + 1 < len(ev) else len(bt)
            if nxt - i < 1 and c is not None:
                continue
            if out and out[-1][1] == c:
                continue
            out.append((i, c))
        return out

    out = build()
    ch = [i for i, c in out if c is not None]
    phase = int(np.argmax([sum(1 for i in ch if i % 4 == ph) for ph in range(4)])) if ch else 0
    out = build(phase)
    events = [(round(float(bt[i]), 3), c) for i, c in out if c is not None]
    ends = [round(float(bt[i]), 3) for i, c in out if c is None]
    # tónina z chromy (Krumhansl) – ChordMini ji nedává
    BC = beat_chroma(chroma(load(inst_path)), beats, dur)
    root, minor = key_of(BC.sum(0))
    last_end = max((b for a, b, c in segs if c is not None), default=None)   # kdy hudba opravdu dozní
    return {'key': (root, minor), 'phase': phase, 'events': events, 'fit': None, 'ends': ends, 'engine': 'chordmini',
            'lastEnd': last_end}


# ---------------------------------------------------------------- akordy do textu
def apply(lines, sync, det, beat):
    """Vloží akordy (det['events']) do lines + sync.lines[].c. Vrátí (lines, sync, info)."""
    lines = json.loads(json.dumps(lines)); sync = json.loads(json.dumps(sync))
    sl = sync['lines']
    spans = []                                      # (index řádku, začátek, konec) zpívaných řádků
    for i, s in enumerate(sl):
        w = s.get('w') or []
        if w:
            spans.append((i, min(x[2] for x in w), max(x[3] for x in w)))
    ev = det['events']
    bar = 4 * beat
    out_l, out_s = [], []

    def text_less(evs, section):
        for k in range(0, len(evs), 4):
            part = evs[k:k + 4]
            out_l.append({'text': '', 'section': section if k == 0 else None,
                          'chords': [{'pos': p, 'root': r, 'q': qual(m), 'bass': None} for p, (t, (r, m)) in enumerate(part)]})
            out_s.append({'w': [], 'c': [[p, t] for p, (t, _) in enumerate(part)]})

    lead = 0.35                                     # akord těsně před prvním slovem patří k řádku
    used = set()
    span_i = 0
    for n, (i, a, b) in enumerate(spans):
        prev_end = spans[n - 1][2] if n else -1e9
        # akordy v mezeře před řádkem (intro / mezihra), když je mezera aspoň 1,5 taktu
        gap_ev = [e for e in ev if prev_end + lead <= e[0] < a - lead and id(e) not in used]
        if gap_ev and (a - max(prev_end, 0)) >= 1.5 * bar:
            for e in gap_ev: used.add(id(e))
            text_less(gap_ev, 'intro' if n == 0 else 'inter')
        nxt = spans[n + 1][1] if n + 1 < len(spans) else b + bar * 0.75 + lead   # po posledním slově = outro
        mine = [e for e in ev if id(e) not in used and e[0] < nxt - lead]
        # přidat i řádky, které mezi zpívanými řádky ležely (prázdné atd.) – zachovat pořadí
        while span_i < i:
            if (lines[span_i].get('text') or '').strip() or lines[span_i].get('chords'):
                out_l.append(lines[span_i]); out_s.append(sl[span_i])
            span_i += 1
        l, s = lines[i], sl[i]
        words = sorted(s['w'])
        chords, cs, last = [], [], -1
        # akord, který zní na začátku řádku (změna byla ještě v předchozím řádku) – zopakovat
        sounding = [e for e in ev if e[0] <= a - lead]
        if sounding and (not mine or mine[0][0] > a + beat * 1.05):
            r, m = sounding[-1][1]
            chords.append({'pos': words[0][0], 'root': r, 'q': qual(m), 'bass': None}); last = words[0][0]
        for e in mine:
            used.add(id(e))
            t, (r, m) = e
            # slovo, které zazní nejblíž po změně (lehce i před ní)
            cand = [w for w in words if w[0] > last]
            if not cand:
                pos = last + 2
            else:
                w = min(cand, key=lambda w: abs(w[2] - t) + (0.25 if w[2] < t - 0.15 else 0))
                pos = w[0]
            if chords and chords[-1]['root'] == r and chords[-1]['q'] == qual(m):
                continue
            chords.append({'pos': pos, 'root': r, 'q': qual(m), 'bass': None}); cs.append([pos, t]); last = pos
        out_l.append({**l, 'chords': chords}); out_s.append({**s, 'c': cs})
        span_i = i + 1
    while span_i < len(lines):
        if (lines[span_i].get('text') or '').strip() or lines[span_i].get('chords'):
            out_l.append(lines[span_i]); out_s.append(sl[span_i])
        span_i += 1
    rest = [e for e in ev if id(e) not in used]
    if rest:
        text_less(rest, 'outro')
    sync['lines'] = out_s
    return out_l, sync, {'chords': sum(len(l['chords']) for l in out_l), 'lines': len(out_l)}


def last_len(inst_path, t, beat, end):
    """Jak dlouho má svítit poslední akord: do posledního úderu (náběh hlasitosti v doprovodu) + 1 doba,
    nejvýš do konce hudby, aspoň 1 doba – když už se nehraje a jen doznívá, zhasne."""
    x = load(inst_path)
    h = int(SR * 0.05)
    a, b = int(t * SR), min(len(x), int(end * SR))
    if b - a < 4 * h:
        return round(max(beat, end - t), 3)
    e = np.array([np.sqrt(np.mean(x[i:i + h] ** 2)) + 1e-6 for i in range(a, b - h, h)])
    flux = np.maximum(0, np.diff(np.log(e)))
    hits = np.where(flux > max(0.35, np.percentile(flux, 90)))[0]
    last_hit = t + ((hits[-1] + 1) * 0.05 if len(hits) else 0)
    return round(min(end - t, max(beat, last_hit + beat - t)), 3)


def needs_chords(lines):
    return not any(l.get('chords') for l in lines)


def run(lines, sync, inst_path):
    beats = sync.get('beats') or []
    if len(beats) < 16:
        raise RuntimeError('málo dob')
    dur = sync.get('dur') or beats[-1] + 2
    det = None
    if chordmini_available():
        try:
            det = detect_cm(inst_path, beats, dur)
        except Exception as e:                       # ChordMini selhal → náhradní chroma
            print('ChordMini selhal:', e, flush=True)
    if det is None:
        det = detect(inst_path, beats, dur)
    beat = float(np.median(np.diff(beats)))
    nl, ns, info = apply(lines, sync, det, beat)
    ns['meter'] = 4; ns['bar0'] = det['phase']
    if det['events']:
        ns['lastLen'] = last_len(inst_path, det['events'][-1][0], beat, det.get('lastEnd') or dur)
    info.update(key=chord_name(*det['key']), fit=det['fit'], phase=det['phase'], engine=det['engine'])
    return nl, ns, det, info


def main():
    from queue_worker import Queue, HELPER, STEMS_DIR
    sid = sys.argv[1]
    q = Queue(None)
    row = q.rest('GET', f'songs?id=eq.{sid}&select=*')[0]
    data = row['data']
    inst = STEMS_DIR / sid / 'no_vocals.mp3'
    nl, ns, det, info = run(data['lines'], data['sync'], str(inst))
    beats = data['sync']['beats']
    # postup po taktech (jen názvy akordů)
    ph = det['phase']; ev = det['events']; k = 0; bars = []
    for b in range(ph, len(beats), 4):
        t0, t1 = beats[b], beats[b + 4] if b + 4 < len(beats) else 1e9
        cur = [chord_name(*c) for t, c in ev if t0 - 0.05 <= t < t1 - 0.05]
        bars.append(' '.join(cur) or '·')
    print(json.dumps(info, ensure_ascii=False))
    print(' | '.join(bars))
    if '--save' in sys.argv:
        bk = HELPER / 'tmp' / 'zalohy' / f'{sid}_pred_akordy_{int(time.time())}.json'
        bk.write_text(json.dumps(row, ensure_ascii=False), encoding='utf-8')
        data['lines'] = nl; data['sync'] = ns
        data['key'] = {'root': det['key'][0], 'minor': bool(det['key'][1])}
        q.rest('PATCH', f'songs?id=eq.{sid}', {'data': data})
        print('uloženo, záloha', bk.name)


if __name__ == '__main__':
    main()
