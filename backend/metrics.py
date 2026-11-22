"""Ограниченный thread-safe runtime registry; только фиксированные неперсональные labels."""

import threading
import time
from contextlib import closing
import json

CHANNELS = ('web', 'telegram')
OPERATIONS = ('detect', 'identify', 'save')
MODEL_OPERATIONS = ('detect', 'identify')
MODEL_OUTCOMES = ('success', 'timeout', 'unavailable', 'invalid')
KINDS = ('confirm', 'correct', 'unknown')
BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, float('inf'))


def label(value):
    return value.replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.in_flight = {c: 0 for c in CHANNELS}
        self.totals = {(c, op, outcome): 0 for c in CHANNELS for op in OPERATIONS for outcome in ('success', 'error')}
        self.histograms = {(c, op): [0.0, [0] * len(BUCKETS)] for c in CHANNELS for op in OPERATIONS}
        self.model_totals = {(op, outcome): 0 for op in MODEL_OPERATIONS for outcome in MODEL_OUTCOMES}
        self.model_histograms = {op: [0.0, [0] * len(BUCKETS)] for op in MODEL_OPERATIONS}

    @staticmethod
    def observe(histogram, elapsed):
        histogram[0] += elapsed
        for index, bound in enumerate(BUCKETS):
            histogram[1][index] += int(elapsed <= bound)

    @staticmethod
    def histogram_lines(name, labels, histogram):
        total, buckets = histogram
        lines = []
        for bound, count in zip(BUCKETS, buckets):
            le = '+Inf' if bound == float('inf') else str(bound)
            lines.append(f'{name}_bucket{{{labels},le="{le}"}} {count}')
        lines.append(f'{name}_sum{{{labels}}} {total}')
        lines.append(f'{name}_count{{{labels}}} {buckets[-1]}')
        return lines

    def model(self, operation, outcome, elapsed):
        # Время полного обращения к сервису модели, включая сеть; label без ID/фото.
        with self.lock:
            self.model_totals[operation, outcome] += 1
            self.observe(self.model_histograms[operation], max(0.0, elapsed))

    def start(self, channel, operation):
        with self.lock:
            self.in_flight[channel] += 1
        return channel, operation, time.monotonic()

    def finish(self, ticket, success):
        channel, operation, started = ticket
        elapsed = max(0.0, time.monotonic() - started)
        with self.lock:
            self.in_flight[channel] -= 1
            self.totals[channel, operation, 'success' if success else 'error'] += 1
            self.observe(self.histograms[channel, operation], elapsed)

    def render(self, store):
        feedback = {(kind, channel): 0 for kind in KINDS for channel in CHANNELS}
        with closing(store.connect()) as db:
            for (raw,) in db.execute('SELECT result FROM decisions'):
                result = json.loads(raw)
                feedback[result['type'], result['channel']] += 1
        lines = ['# TYPE cushki_backend_info gauge',
                 f'cushki_backend_info{{mode="{store.mode}",revision="{label(store.config.revision)}"}} 1',
                 '# TYPE cushki_requests_total counter', '# TYPE cushki_request_duration_seconds histogram',
                 '# TYPE cushki_requests_in_flight gauge', '# TYPE cushki_feedback_total counter',
                 '# TYPE cushki_model_requests_total counter', '# TYPE cushki_model_duration_seconds histogram']
        with self.lock:
            for channel in CHANNELS:
                lines.append(f'cushki_requests_in_flight{{channel="{channel}"}} {self.in_flight[channel]}')
                for operation in OPERATIONS:
                    labels = f'channel="{channel}",operation="{operation}"'
                    for outcome in ('success', 'error'):
                        lines.append(f'cushki_requests_total{{{labels},outcome="{outcome}"}} {self.totals[channel, operation, outcome]}')
                    lines += self.histogram_lines('cushki_request_duration_seconds', labels, self.histograms[channel, operation])
                for kind in KINDS:
                    lines.append(f'cushki_feedback_total{{type="{kind}",channel="{channel}"}} {feedback[kind, channel]}')
            if store.model:
                for operation in MODEL_OPERATIONS:
                    for outcome in MODEL_OUTCOMES:
                        lines.append(f'cushki_model_requests_total{{operation="{operation}",outcome="{outcome}"}} '
                                     f'{self.model_totals[operation, outcome]}')
                    lines += self.histogram_lines('cushki_model_duration_seconds', f'operation="{operation}"',
                                                  self.model_histograms[operation])
        return ('\n'.join(lines) + '\n').encode()
