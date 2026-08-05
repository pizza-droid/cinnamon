"""End-to-end resolve test: 100+ real titles through `cinnamon watch --info-only`.

Run directly:  python tests/test_resolve_100.py [--workers N] [--only SUBSTR]

This DOES touch the network (TMDB-free: scrapers resolve by TMDB id) and
spawns one subprocess per title, 8 concurrent by default. Each subprocess
runs the real CLI in an isolated config/data dir so nothing in the real
~/.config is touched.

Outcomes:
  RESOLVED   "Stream ready!" - a scraper found a stream
  NO_SOURCE  all scrapers tried, none found (valid for old/obscure titles)
  CRASH      traceback in output - FAIL
  TIMEOUT    subprocess exceeded per-case timeout - FAIL
  ODD        nonzero exit without traceback - worth a look

Exit code is 0 only if no CRASH/TIMEOUT/ODD.
"""

import argparse
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# (tmdb_id, kind, label) - collected live via the keyless EmbedClient search
# (api.2embed.cc mirrors TMDB), so ids are real and current. Labels are the
# search result titles, not our expectations.
CORPUS = [
(27205, "movie", 'Inception'),
    (155, "movie", 'The Dark Knight'),
    (157336, "movie", 'Interstellar'),
    (603, "movie", 'The Matrix'),
    (680, "movie", 'Pulp Fiction'),
    (238, "movie", 'The Godfather'),
    (278, "movie", 'The Shawshank Redemption'),
    (13, "movie", 'Forrest Gump'),
    (597, "movie", 'Titanic'),
    (671, "movie", "Harry Potter and the Philosopher's Stone"),
    (578, "movie", 'Jaws'),
    (769, "movie", 'GoodFellas'),
    (274, "movie", 'The Silence of the Lambs'),
    (98, "movie", 'Gladiator'),
    (24, "movie", 'Kill Bill: Vol. 1'),
    (807, "movie", 'Se7en'),
    (77, "movie", 'Memento'),
    (550, "movie", 'Fight Club'),
    (106646, "movie", 'The Wolf of Wall Street'),
    (24428, "movie", 'The Avengers'),
    (299536, "movie", 'Avengers: Infinity War'),
    (284052, "movie", 'Doctor Strange'),
    (315635, "movie", 'Spider-Man: Homecoming'),
    (324857, "movie", 'Spider-Man: Into the Spider-Verse'),
    (346698, "movie", 'Barbie'),
    (315162, "movie", 'Puss in Boots: The Last Wish'),
    (508943, "movie", 'Luca'),
    (508442, "movie", 'Soul'),
    (301528, "movie", 'Toy Story 4'),
    (8587, "movie", 'The Lion King'),
    (373571, "movie", 'Godzilla: King of the Monsters'),
    (399566, "movie", 'Godzilla vs. Kong'),
    (181808, "movie", 'Star Wars: The Last Jedi'),
    (140607, "movie", 'Star Wars: The Force Awakens'),
    (11, "movie", 'Star Wars'),
    (1891, "movie", 'The Empire Strikes Back'),
    (1892, "movie", 'Return of the Jedi'),
    (533535, "movie", 'Deadpool & Wolverine'),
    (383498, "movie", 'Deadpool 2'),
    (286217, "movie", 'The Martian'),
    (138843, "movie", 'The Conjuring'),
    (259693, "movie", 'The Conjuring 2'),
    (228150, "movie", 'Fury'),
    (118340, "movie", 'Guardians of the Galaxy'),
    (283995, "movie", 'Guardians of the Galaxy Vol. 2'),
    (447365, "movie", 'Guardians of the Galaxy Vol. 3'),
    (1234821, "movie", 'Jurassic World Rebirth'),
    (475557, "movie", 'Joker'),
    (889737, "movie", 'Joker: Folie à Deux'),
    (1084244, "movie", 'Toy Story 5'),
    (863, "movie", 'Toy Story 2'),
    (10193, "movie", 'Toy Story 3'),
    (414906, "movie", 'The Batman'),
    (872585, "movie", 'Oppenheimer'),
    (438631, "movie", 'Dune'),
    (693134, "movie", 'Dune: Part Two'),
    (245891, "movie", 'John Wick'),
    (76341, "movie", 'Mad Max: Fury Road'),
    (49051, "movie", 'The Hobbit: An Unexpected Journey'),
    (120, "movie", 'The Lord of the Rings: The Fellowship of the Ring'),
    (121, "movie", 'The Lord of the Rings: The Two Towers'),
    (122, "movie", 'The Lord of the Rings: The Return of the King'),
    (672, "movie", 'Harry Potter and the Chamber of Secrets'),
    (673, "movie", 'Harry Potter and the Prisoner of Azkaban'),
    (674, "movie", 'Harry Potter and the Goblet of Fire'),
    (675, "movie", 'Harry Potter and the Order of the Phoenix'),
    (767, "movie", 'Harry Potter and the Half-Blood Prince'),
    (12445, "movie", 'Harry Potter and the Deathly Hallows: Part 2'),
    (12444, "movie", 'Harry Potter and the Deathly Hallows: Part 1'),
    (70160, "movie", 'The Hunger Games'),
    (101299, "movie", 'The Hunger Games: Catching Fire'),
    (131631, "movie", 'The Hunger Games: Mockingjay - Part 1'),
    (131634, "movie", 'The Hunger Games: Mockingjay - Part 2'),
    (530915, "movie", '1917'),
    (374720, "movie", 'Dunkirk'),
    (361743, "movie", 'Top Gun: Maverick'),
    (109445, "movie", 'Frozen'),
    (490935, "movie", 'A Frozen Christmas 2'),
    (1108427, "movie", 'Moana'),
    (269149, "movie", 'Zootopia'),
    (150540, "movie", 'Inside Out'),
    (1022789, "movie", 'Inside Out 2'),
    (354912, "movie", 'Coco'),
    (568124, "movie", 'Encanto'),
    (177572, "movie", 'Big Hero 6'),
    (1087192, "movie", 'How to Train Your Dragon'),
    (9502, "movie", 'Kung Fu Panda'),
    (1315772, "movie", 'Minions & Monsters'),
    (20352, "movie", 'Despicable Me'),
    (93456, "movie", 'Despicable Me 2'),
    (324852, "movie", 'Despicable Me 3'),
    (808, "movie", 'Shrek'),
    (809, "movie", 'Shrek 2'),
    (12, "movie", 'Finding Nemo'),
    (127380, "movie", 'Finding Dory'),
    (585, "movie", 'Monsters, Inc.'),
    (62211, "movie", 'Monsters University'),
    (920, "movie", 'Cars'),
    (438695, "movie", "Sing 2"),    (14160, "movie", 'Up'),
    (9806, "movie", 'The Incredibles'),
    (260513, "movie", 'Incredibles 2'),
    (2062, "movie", 'Ratatouille'),
    (10144, "movie", 'The Little Mermaid'),
    (812, "movie", 'Aladdin'),
    (10020, "movie", 'Beauty and the Beast'),
    (82690, "movie", 'Wreck-It Ralph'),
    (412117, "movie", 'The Secret Life of Pets 2'),
    (1396749, "movie", 'Wild Sing'),
    (38055, "movie", 'Megamind'),
    (1396, "tv", 'Breaking Bad'),
    (60059, "tv", 'Better Call Saul'),
    (1399, "tv", 'Game of Thrones'),
    (94997, "tv", 'House of the Dragon'),
    (1418, "tv", 'The Big Bang Theory'),
    (1668, "tv", 'Friends'),
    (2316, "tv", 'The Office'),
    (1622, "tv", 'Supernatural'),
    (1402, "tv", 'The Walking Dead'),
    (60735, "tv", 'The Flash'),
    (1412, "tv", 'Arrow'),
    (48866, "tv", 'The 100'),
    (66732, "tv", 'Stranger Things'),
    (60625, "tv", 'Rick and Morty'),
    (82856, "tv", 'The Mandalorian'),
    (71912, "tv", 'The Witcher'),
    (76479, "tv", 'The Boys'),
    (18165, "tv", 'The Vampire Diaries'),
    (46896, "tv", 'The Originals'),
    (66788, "tv", '13 Reasons Why'),
    (69050, "tv", 'Riverdale'),
    (75006, "tv", 'The Umbrella Academy'),
    (63174, "tv", 'Lucifer'),
    (70523, "tv", 'Dark'),
    (71446, "tv", 'Money Heist'),
    (93405, "tv", 'Squid Game'),
    (65494, "tv", 'The Crown'),
    (69740, "tv", 'Ozark'),
    (60574, "tv", 'Peaky Blinders'),
    (44217, "tv", 'Vikings'),
    (100088, "tv", 'The Last of Us'),
    (119051, "tv", 'Wednesday'),
    (136315, "tv", 'The Bear'),
    (76331, "tv", 'Succession'),
    (73586, "tv", 'Yellowstone'),
    (85552, "tv", 'Euphoria'),
    (19885, "tv", 'Sherlock'),
    (57243, "tv", 'Doctor Who'),
    (42009, "tv", 'Black Mirror'),
    (63247, "tv", 'Westworld'),
    (63351, "tv", 'Narcos'),
    (1100, "tv", 'How I Met Your Mother'),
    (2691, "tv", 'Two and a Half Men'),
    (1421, "tv", 'Modern Family'),
    (456, "tv", 'The Simpsons'),
    (1434, "tv", 'Family Guy'),
    (2190, "tv", 'South Park'),
    (1400, "tv", 'Seinfeld'),
    (48891, "tv", 'Brooklyn Nine-Nine'),
    (8592, "tv", 'Parks and Recreation'),
    (18347, "tv", 'Community'),
    (67070, "tv", 'Fleabag'),
    (87739, "tv", "The Queen's Gambit"),
    (83867, "tv", 'Andor'),
    (114461, "tv", 'Ahsoka'),
    (92830, "tv", 'Obi-Wan Kenobi'),
    (103051, "tv", 'Paatal Lok'),
    (85271, "tv", 'WandaVision'),
    (92749, "tv", 'Moon Knight'),
    (92782, "tv", 'Ms. Marvel'),
    (92783, "tv", 'She-Hulk: Attorney at Law'),
    (95557, "tv", 'INVINCIBLE'),
    (69478, "tv", "The Handmaid's Tale"),
    (66573, "tv", 'The Good Place'),
    (63639, "tv", 'The Expanse'),
    (4613, "tv", 'Band of Brothers'),
    (87108, "tv", 'Chernobyl'),
    (63333, "tv", 'The Last Kingdom'),
    (2288, "tv", 'Prison Break'),
    (223564, "tv", 'The 100 Girlfriends Who Really, Really, Really, Really, REALLY Love You'),
    (1429, "tv", 'Attack on Titan'),
    (85937, "tv", 'Demon Slayer: Kimetsu no Yaiba'),
    (95479, "tv", 'JUJUTSU KAISEN'),
    (65930, "tv", 'My Hero Academia'),
    (46260, "tv", 'Naruto'),
    (31910, "tv", 'Naruto Shippūden'),
    (111110, "tv", 'ONE PIECE'),
    (30984, "tv", 'Bleach'),
    (12971, "tv", 'Dragon Ball Z'),
    (62715, "tv", 'Dragon Ball Super'),
    (31911, "tv", 'Fullmetal Alchemist: Brotherhood'),
    (13916, "tv", 'Death Note'),
    (61374, "tv", 'Tokyo Ghoul'),
    (45782, "tv", 'Sword Art Online'),
    (45952, "tv", 'Hunter x Hunter'),
    (63926, "tv", 'One-Punch Man'),
    (67075, "tv", 'Mob Psycho 100'),
    (42509, "tv", 'Steins;Gate'),
    (30991, "tv", 'Cowboy Bebop'),
    (890, "tv", 'Neon Genesis Evangelion'),
    (129, "movie", "Spirited Away"),
    (9860, "tv", 'Name Your Adventure'),
    (378064, "movie", "A Silent Voice: The Movie"),
    (114410, "tv", 'Chainsaw Man'),
    (120089, "tv", 'SPY x FAMILY'),
    (88803, "tv", 'Vinland Saga'),
    (31724, "tv", 'Code Geass: Lelouch of the Rebellion'),
    (60863, "tv", 'Haikyu!!'),
    (61663, "tv", 'Your Lie in April'),
    (83121, "tv", 'Kaguya-sama: Love Is War'),
    (110070, "tv", 'Horimiya'),
    (207468, "tv", 'Kaiju No. 8'),
    (127532, "tv", 'Solo Leveling'),
    (209867, "tv", "Frieren: Beyond Journey's End"),
    (65942, "tv", 'Re:ZERO -Starting Life in Another World-'),
    (86031, "tv", 'Dr. STONE'),
]

RESOLVED = "RESOLVED"
NO_SOURCE = "NO_SOURCE"
CRASH = "CRASH"
TIMEOUT = "TIMEOUT"
ODD = "ODD"

results = []
results_lock = threading.Lock()


def _classify(out):
    if "Traceback" in out:
        return CRASH
    if "Stream ready!" in out:
        return RESOLVED
    if any(tok in out for tok in ("No sources returned", "No HTTP stream found",
                                  "not yet encoded", "not available",
                                  "No sources found")):
        return NO_SOURCE
    return ODD


def _run_case(case, config_dir):
    tmdb_id, kind, label = case
    args = [sys.executable, "-m", "cinnamon.cli", "watch",
            "--id", str(tmdb_id), "-t", kind, "--info-only"]
    if kind == "tv":
        args += ["-s", "1", "-e", "1"]
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = config_dir
    env["XDG_DATA_HOME"] = config_dir
    env["TMDB_API_KEY"] = ""
    t0 = time.time()
    try:
        p = subprocess.run(args, capture_output=True, text=True,
                           timeout=180, env=env)
        status = _classify(p.stdout + p.stderr)
        tail = (p.stdout + p.stderr)[-400:]
    except subprocess.TimeoutExpired:
        status = TIMEOUT
        tail = "(timeout)"
    if status == ODD:
        # Transient failure under concurrency (rate limits, connection
        # churn): retry once before flagging.
        try:
            p = subprocess.run(args, capture_output=True, text=True,
                               timeout=180, env=env)
            retry = _classify(p.stdout + p.stderr)
            if retry in (RESOLVED, NO_SOURCE):
                status = retry
            tail = (p.stdout + p.stderr)[-400:]
        except subprocess.TimeoutExpired:
            pass
    elapsed = time.time() - t0
    with results_lock:
        results.append((label, kind, tmdb_id, status, elapsed, tail))
        done = len(results)
        print(f"\r  {done}/{len(CORPUS)} done - last: {label} [{status}]",
              end="", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--only", default=None, help="run only labels containing SUBSTR")
    parser.add_argument("--list", action="store_true", help="print corpus and exit")
    args = parser.parse_args()

    cases = CORPUS
    if args.only:
        cases = [c for c in cases if args.only.lower() in c[2].lower()]
    if args.list:
        for tmdb_id, kind, label in cases:
            print(f"{tmdb_id:7d} {kind:5s} {label}")
        return
    if not cases:
        print("no cases matched --only")
        return

    print(f"resolving {len(cases)} titles with {args.workers} workers "
          f"(isolated config, keyless)...")
    with tempfile.TemporaryDirectory(prefix="cinnamon-test-") as cfg:
        import json
        with open(os.path.join(cfg, "config.json"), "w") as f:
            json.dump({"_update_check": time.time() + 7 * 86400}, f)
        t_start = time.time()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(_run_case, case, cfg) for case in cases]
            for fut in futures:
                fut.result()
        elapsed_total = time.time() - t_start

    print()
    print("=" * 72)
    counts = {s: 0 for s in (RESOLVED, NO_SOURCE, CRASH, TIMEOUT, ODD)}
    for _, _, _, status, _, _ in results:
        counts[status] += 1

    print(f"RESOLVED  {counts[RESOLVED]:4d}  (real stream found)")
    print(f"NO_SOURCE {counts[NO_SOURCE]:4d}  (titles all scrapers lack)")
    print(f"CRASH     {counts[CRASH]:4d}")
    print(f"TIMEOUT   {counts[TIMEOUT]:4d}")
    print(f"ODD       {counts[ODD]:4d}")
    print(f"wall time {elapsed_total:.0f}s across {args.workers} workers "
          f"(per-case avg {elapsed_total * args.workers / max(len(cases), 1):.1f}s)")
    print("=" * 72)

    bad = [r for r in results if r[3] in (CRASH, TIMEOUT, ODD)]
    for label, kind, tmdb_id, status, elapsed, tail in sorted(
            results, key=lambda r: r[2]):
        if status != RESOLVED:
            print(f"  {status:9s} {kind:5s} {tmdb_id:7d} {label} "
                  f"({elapsed:.0f}s)")
            tail_lines = [line for line in tail.splitlines() if line.strip()][-3:]
            for line in tail_lines:
                print(f"      | {line.strip()}")
    if bad:
        print(f"{len(bad)} failures - inspect the CLI output manually")
        return 1
    print(f"all {len(cases)} cases survived; {counts[RESOLVED]} resolved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
