"""CPU diarization and bounded, in-memory speaker tracking for caption sessions."""
from collections import OrderedDict
import io
import math
import time
import wave

import numpy as np
from scipy.signal import resample_poly
import sherpa_onnx


def speaker_label(index):
    label = ''
    while index >= 0:
        label = chr(65 + index % 26) + label
        index = index // 26 - 1
    return label


class SpeakerTracker:
    def __init__(self, max_sessions=64, ttl=1800):
        self.sessions = OrderedDict()
        self.max_sessions = max_sessions
        self.ttl = ttl

    def assign(self, session, embedding, reserved=()):
        now = time.monotonic()
        for name in list(self.sessions):
            if now - self.sessions[name]['used'] > self.ttl:
                del self.sessions[name]
        state = self.sessions.setdefault(session, {'used': now, 'voices': []})
        state['used'] = now
        self.sessions.move_to_end(session)
        while len(self.sessions) > self.max_sessions:
            self.sessions.popitem(last=False)
        vector = np.asarray(embedding, dtype=np.float32)
        norm = np.linalg.norm(vector)
        if not np.isfinite(vector).all() or norm < 1e-6:
            return None, None
        vector = vector / norm
        voices = state['voices']
        scores = sorted(((float(np.dot(vector, voice)), i) for i, voice in enumerate(voices)), reverse=True)
        if scores:
            score, index = scores[0]
            if score >= 0.65:
                if speaker_label(index) in reserved or (len(scores) > 1 and score - scores[1][0] < 0.08):
                    return None, score
                updated = voices[index] * 0.9 + vector * 0.1
                voices[index] = updated / np.linalg.norm(updated)
                return speaker_label(index), score
            if score > 0.45:
                return None, score
        if len(voices) >= 32:
            return None, None
        voices.append(vector)
        return speaker_label(len(voices) - 1), None


def clean_intervals(turns, speaker):
    clean = []
    for turn in turns:
        if turn['speaker'] != speaker:
            continue
        parts = [(turn['start'], turn['end'])]
        for other in turns:
            if other['speaker'] == speaker:
                continue
            remaining = []
            for start, end in parts:
                if other['end'] <= start or other['start'] >= end:
                    remaining.append((start, end))
                else:
                    if other['start'] > start:
                        remaining.append((start, other['start']))
                    if other['end'] < end:
                        remaining.append((other['end'], end))
            parts = remaining
        clean.extend((start, end) for start, end in parts if end - start >= 0.8)
    return clean


def align_words(words, turns, identities):
    rows = []
    for word in words:
        start, end = float(word['start']), float(word['end'])
        duration = max(0.01, end - start)
        coverage = {}
        for turn in turns:
            overlap = max(0, min(end, turn['end']) - max(start, turn['start']))
            coverage[turn['speaker']] = coverage.get(turn['speaker'], 0) + overlap
        ranked = sorted(coverage.items(), key=lambda item: item[1], reverse=True)
        overlapped = bool(len(ranked) > 1 and ranked[1][1] / duration >= 0.2)
        speaker, confidence = None, None
        if ranked and ranked[0][1] / duration >= 0.6 and not overlapped:
            speaker, confidence = identities.get(ranked[0][0], (None, None))
        if rows and rows[-1]['speaker'] == speaker and rows[-1]['overlap'] == overlapped:
            rows[-1]['text'] += word['word']
            rows[-1]['end'] = end
        else:
            rows.append({'start': start, 'end': end, 'text': word['word'],
                         'speaker': speaker, 'speaker_similarity': confidence, 'overlap': overlapped})
    for row in rows:
        row['text'] = row['text'].strip()
    return [row for row in rows if row['text']]


class Diarizer:
    def __init__(self, model_dir):
        embedding_path = str(model_dir / 'embedding.onnx')
        embedding = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=embedding_path, num_threads=2, provider='cpu')
        config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(model_dir / 'sherpa-onnx-pyannote-segmentation-3-0' / 'model.onnx'),
                    window_shift_ratio=0.5), num_threads=2, provider='cpu'),
            embedding=embedding,
            clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            min_duration_on=0.3, min_duration_off=0.3)
        if not config.validate() or not embedding.validate():
            raise RuntimeError('Diarization model files are missing or invalid')
        self.pipeline = sherpa_onnx.OfflineSpeakerDiarization(config)
        self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(embedding)
        self.tracker = SpeakerTracker()

    def classify(self, body, words, session):
        with wave.open(io.BytesIO(body), 'rb') as wav:
            rate, channels = wav.getframerate(), wav.getnchannels()
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype(np.float32) / 32768
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        divisor = math.gcd(rate, 16000)
        samples = resample_poly(samples, 16000 // divisor, rate // divisor).astype(np.float32)
        turns = [{'start': float(turn.start), 'end': float(turn.end), 'speaker': int(turn.speaker)}
                 for turn in self.pipeline.process(samples).sort_by_start_time()]
        identities, reserved = {}, set()
        for local_id in sorted({turn['speaker'] for turn in turns}):
            intervals = clean_intervals(turns, local_id)
            if sum(end - start for start, end in intervals) < 1.2:
                identities[local_id] = (None, None)
                continue
            waveform = np.concatenate([samples[int(start * 16000):int(end * 16000)] for start, end in intervals])
            stream = self.extractor.create_stream()
            stream.accept_waveform(sample_rate=16000, waveform=waveform)
            stream.input_finished()
            if not self.extractor.is_ready(stream):
                identities[local_id] = (None, None)
                continue
            identity = self.tracker.assign(session, self.extractor.compute(stream), reserved)
            identities[local_id] = identity
            if identity[0]:
                reserved.add(identity[0])
        return align_words(words, turns, identities)
