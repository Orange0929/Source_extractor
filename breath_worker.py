"""CPU-only Respiro inference. Keep native libraries outside the HTTP server."""
import json
import subprocess
import sys

import numpy as np
import onnxruntime as ort


def mel_bank():
    # Slaney mel scale and area-normalized triangular filters, 16 kHz / 400 FFT.
    step = np.log(6.4) / 27
    m = np.linspace(0, 15 + np.log(8) / step, 130)
    edges = np.where(m < 15, m * (200 / 3), 1000 * np.exp(step * (m - 15)))
    ramps = edges[:, None] - np.arange(201) * 40
    widths = np.diff(edges)[:, None]
    triangles = np.minimum(-ramps[:-2] / widths[:-1], ramps[2:] / widths[1:])
    return (np.maximum(0, triangles) * (2 / (widths[:-1] + widths[1:]))).astype('f')


BANK = mel_bank()
WINDOW = np.hanning(401)[:-1].astype('f')


def features(x):
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(x, 200), 400)[::160]
    power = np.abs(np.fft.rfft(frames * WINDOW)) ** 2
    db = 10 * np.log10(np.maximum(BANK @ power.astype('f').T, 1e-10))
    db = np.maximum(db - db.max(), -80)
    variance = db.var(axis=0, ddof=1)
    crossings = np.abs(np.diff(np.sign(frames))).sum(axis=1) / 800
    return np.stack(np.broadcast_arrays(db, variance, crossings))[None].astype('f')


def detect(session, audio, start, count):
    # Context affects short utterances. Keep the native pass and combine it
    # with a second pass whose edges are surrounded by a second of silence.
    offset = start // 160
    best = np.zeros(count, dtype='f')
    for pad in (0, 16000):
        samples = np.pad(audio, (pad, pad + max(0, 16000 - len(audio))))
        pred = session.run(None, {'feat': features(samples)})[0].reshape(-1)
        first = offset + pad // 160
        scores = pred[first:first + count]
        if len(scores) != count or not np.isfinite(scores).all():
            raise ValueError('모델 출력 길이 또는 값 오류')
        np.maximum(best, scores, out=best)
    # A model can assign high scores to leading silence. Measure the actual
    # samples in each 10 ms bin, not the padded features.
    segment = audio[start:start + count * 160]
    frames = np.pad(segment, (0, count * 160 - len(segment))).reshape(count, 160)
    best[frames.std(axis=1) < 0.00025] = 0
    return best


def analyze(session, path):
    # Limit attention memory on long recordings. Include context at both seams.
    cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-i', path, '-map', '0:a:0',
           '-ac', '1', '-ar', '16000', '-f', 'f32le', '-']
    values = []
    block, pad = 16000 * 20, 16000
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as p:
        try:
            audio = np.empty(0, dtype='f')
            start = 0
            while True:
                raw = p.stdout.read((start + block + pad - len(audio)) * 4)
                audio = np.concatenate((audio, np.frombuffer(raw, dtype='<f4')))
                size = min(block, len(audio) - start)
                if size <= 0:
                    break
                count = (size + 159) // 160
                if np.max(np.abs(audio)) < 1e-6:
                    values.extend([0] * count)
                else:
                    scores = detect(session, audio, start, count)
                    values.extend(np.rint(scores.clip(0, 1) * 255).astype('uint8').tolist())
                if size < block:
                    break
                audio = audio[start + block - pad:]
                start = pad
        finally:
            p.stdout.close()
    if p.returncode or not values:
        raise ValueError('FFmpeg 오디오 읽기 실패')
    return bytes(values).hex()


if __name__ == '__main__':
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    model = ort.InferenceSession(sys.argv[1], options, providers=['CPUExecutionProvider'])
    for line in sys.stdin:
        try:
            print(json.dumps({'scores': analyze(model, json.loads(line))}), flush=True)
        except Exception as exc:
            print(json.dumps({'error': str(exc)[:300]}), flush=True)
