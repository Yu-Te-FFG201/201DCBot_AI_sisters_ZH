"""Conservative local frequency evidence, not a semantic model or probability."""
import math

MIN_WINNER_ZIPF = 3.5
MIN_RATIO = 10.0


class CommonWordRanker:
    def __init__(self, frequencies=None, normalize=None):
        self.frequencies = frequencies
        self.normalize = normalize

    def narrow(self, candidates):
        if len(candidates) <= 1:
            return candidates
        # Load only for ambiguous spans; never tokenize or query a remote service.
        if self.frequencies is None:
            try:
                from wordfreq import get_frequency_dict
                from opencc import OpenCC
                self.frequencies = get_frequency_dict('zh', wordlist='large')
                self.normalize = OpenCC('t2s').convert
            except (ImportError, OSError):
                return candidates
        normalize = self.normalize or (lambda word: word)
        ranked = sorted(
            ((max(self.frequencies.get(word, 0), self.frequencies.get(normalize(word), 0)), word)
             for word in candidates), reverse=True,
        )
        best, winner = ranked[0]
        second = ranked[1][0]
        if best <= 0 or math.log10(best) + 9 < MIN_WINNER_ZIPF:
            return candidates
        # Treat absent words as the large-list floor, not zero/infinite confidence.
        if best / max(second, 1e-8) < MIN_RATIO:
            return candidates
        return {winner}
