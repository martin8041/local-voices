"""False-positive / evasion sweep for app/moderation.py (dev only; needs wordfreq)."""
import random, sys
sys.path.insert(0, "app")
from moderation import Moderation
import wordfreq
m = Moderation(); m.custom_block = []; m.custom_allow = set()
words = wordfreq.top_n_list("en", 60000)
hits = [(w, m.check_text(w)) for w in words]
hits = [h for h in hits if h[1]]
print("single-word hits in top 60k:", len(hits)); print(hits[:80])
short = [w for w in wordfreq.top_n_list("en", 5000) if w.isalpha() and len(w) <= 5]
random.seed(1); joins = []
for _ in range(200000):
    n = random.choice((2, 3)); ws = random.sample(short, n); r = m.check_text(" ".join(ws))
    if r: joins.append((" ".join(ws), r))
print("joined-window hits in 200k random phrases:", len(joins)); print(joins[:40])
