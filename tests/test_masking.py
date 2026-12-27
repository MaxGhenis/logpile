"""No key comes out of search, show or `logpile mask`. All keys here are made up while the tests run."""

import json
import random
import string

import pytest
from click.testing import CliRunner

from logpile import masking
from logpile.cli import cli
from logpile.masking import MASK, mask, mask_values

ALNUM = string.ascii_letters + string.digits
URLSAFE = ALNUM + "-_"
HEX = "0123456789abcdef"


def made_up(prefix: str, length: int, letters: str = ALNUM, seed: int = 1) -> str:
    rng = random.Random(f"{prefix}{length}{seed}")
    return prefix + "".join(rng.choice(letters) for _ in range(length))


KINDS = {
    "anthropic": ("sk-" + "ant-api03-", 95, URLSAFE),
    "openai old": ("sk-", 48, ALNUM),
    "openai project": ("sk-" + "proj-", 156, URLSAFE),
    "openai service": ("sk-" + "svcacct-", 120, URLSAFE),
    "openrouter": ("sk-" + "or-v1-", 64, HEX),
    "hugging face": ("hf" + "_", 34, string.ascii_letters),
    "supabase secret": ("sb_" + "secret_", 31, URLSAFE),
    "supabase personal": ("sb" + "p_", 40, HEX),
    "cloudflare account": ("cf" + "at_", 48, ALNUM),
    "cloudflare user": ("cf" + "ut_", 48, ALNUM),
    "github": ("gh" + "p_", 36, ALNUM),
    "github fine": ("github" + "_pat_", 82, ALNUM + "_"),
    "slack": ("xox" + "b-", 50, ALNUM + "-"),
    "aws": ("AK" + "IA", 16, string.ascii_uppercase + string.digits),
    "google": ("AI" + "za", 35, URLSAFE),
    "stripe": ("sk" + "_live_", 32, ALNUM),
    "npm": ("npm" + "_", 36, ALNUM),
    "telegram": ("123456789" + ":AA", 33, URLSAFE),
    "sendgrid": ("SG" + ".", 40, ALNUM),
    "gitlab": ("glp" + "at-", 20, ALNUM),
    "digitalocean": ("dop" + "_v1_", 64, HEX),
    "databricks": ("da" + "pi", 32, HEX),
}
KEYS = [(kind, made_up(*KINDS[kind], seed)) for kind in KINDS for seed in range(5)]


def pieces_left(secret: str, shown: str, size: int = 8) -> list[str]:
    windows = {secret[i : i + size] for i in range(len(secret) - size + 1)}
    return sorted(piece for piece in windows if piece in shown)


SETTINGS = {
    "alone": "{}",
    "in a sentence": "I put {} there, and then it worked.",
    "assignment": 'export SOME_NAME="{}"\nnext line',
    "json": '{{"value": "{}", "other": 1}}',
    "address": "https://example.org/x?key={}&page=2",
    "encoded address": "x%3D{}%26y",
    "colours": "\x1b[32m{}\x1b[0m done",
    "typographic quotes": "the \u201c{}\u201d is there",
    "encoded twice": "x%253D{}%2526y",
    "last thing before a cut": "x" * 300 + " {}",
}


@pytest.mark.parametrize("setting", SETTINGS)
def test_each_kind_of_key(setting):
    for kind, key in KEYS:
        shown = mask(SETTINGS[setting].format(key))
        assert MASK in shown and not pieces_left(key, shown), kind


def test_a_key_in_escaped_text():
    for kind, key in KEYS:
        line = f'say "hello"\nthe key:\n{key}\nthe end'
        for _ in range(3):
            line = json.dumps({"text": line})
            assert not pieces_left(key, mask(line)), kind


@pytest.mark.parametrize("gap", ["\n", "\r\n", "\n    ", "  \n\t", " "])
def test_a_key_across_a_line_break(gap):
    for kind, key in KEYS:
        for at in (len(key) // 3, len(key) // 2, len(key) - 9):
            text = f"the key\n{key[:at]}{gap}{key[at:]}\nordinary words follow"
            for shown in (mask(text), json.loads(mask(json.dumps(text)))):
                assert not pieces_left(key, shown), (kind, at)
                assert "ordinary words follow" in shown


def test_a_key_whose_end_was_cut_off():
    for kind, key in KEYS:
        for length in range(20, len(key)):
            assert not pieces_left(key[:length], mask("the key is " + key[:length]))


SECRET = made_up("", 18, ALNUM, 3)
ODD = made_up("", 8) + "/x@" + made_up("", 9, seed=2)
LONG_SECRET = made_up("", 900, ALNUM, 5)
STATEMENTS = [
    ("https://api.telegram.org/bot{}/getMe", made_up(*KINDS["telegram"], 9)),
    ('{{"refresh_token": "{}"}}', LONG_SECRET),
    ("AWS_SESSION_TOKEN={}", LONG_SECRET),
    ("Authorization: Bearer {}", LONG_SECRET * 2),
    ("API key: {}", SECRET),
    ("AWS Secret Access Key [None]: {}", SECRET),
    ("**Password:** {}", SECRET),
    ("| password | {} |", SECRET),
    ("Password for me@example.org: {}", SECRET),
    ("the password is {}", SECRET),
    ("DB_PASSWORD=abcd{}", "efghijklmnop"),
    ("const password: string = '{}';", SECRET),
    ('api_key: str = "{}"', SECRET),
    ('os.environ.get("API_KEY", "{}")', SECRET),
    ("<password>{}</password>", SECRET),
    ("<key>Password</key>\n<string>{}</string>", SECRET),
    ("machine example.org login me password {}", SECRET),
    ("- name: DB_PASSWORD\n  value: {}", SECRET),
    ("db.example.org:5432:base:me:{}", SECRET),
    ("PASSWORD=ab$c&d(e;f|{}", SECRET),
    ("ENV API_KEY {}", SECRET),
    ("gh secret set API_KEY --body '{}'", SECRET),
    ("tool --db-admin-password {}", SECRET),
    ("security add-generic-password \\\n  -a me \\\n  -w {}", SECRET),
    ("curl 'https://example.org/?a=1&b=2' -sSu me:{}", SECRET),
    ("docker login -u me -p {} example.org", SECRET),
    ("mysql -u me -p{} base", SECRET),
    ("redis-cli -h host -a {} ping", SECRET),
    ("postgresql://me:{}", SECRET),
    ("https://me:{}", SECRET),
    ("password: {}", SECRET),
    ("PGPASSWORD='{}' psql", SECRET),
    ("OPENAI_API_KEY={}", SECRET),
    ('"client_secret": "{}"', SECRET),
    ("my_token => '{}'", SECRET),
    ("tool --password {} --verbose", SECRET),
    ("tool --api-key='{}'", SECRET),
    ("Authorization: Bearer {}", SECRET + SECRET),
    ("-H 'Authorization: Token {}'", SECRET),
    ("security add-generic-password -a me -s it -w {} -U", SECRET),
    ("security add-generic-password -a me -s it -w '{}'", SECRET),
    ("security unlock-keychain -p {} login.keychain", SECRET),
    ("sshpass -p {} ssh host", SECRET),
    ("curl -s -u me:{} https://example.org", SECRET),
    ("postgresql://me:{}@db.example.org:5432/postgres", SECRET),
    ("postgresql://me:{}@db.example.org:5432/postgres", ODD),
    ("redis://:{}@cache.example.org", ODD),
    ("https://me:{}@example.org/x", ODD),
]


@pytest.mark.parametrize("text,secret", STATEMENTS)
def test_what_stands_next_to_a_telling_word(text, secret):
    for shown in (
        mask(text.format(secret)),
        mask(json.dumps({"command": "true\n" + text.format(secret)})),
    ):
        assert MASK in shown and not pieces_left(secret, shown, 8)


def test_a_private_key_whose_lines_begin_with_anything():
    rows = [made_up("", 64, ALNUM + "+/", seed) for seed in range(9)]
    name, block = "RSA PRIVATE" + " KEY", "PGP PRIVATE" + " KEY BLOCK"
    for title, head in (
        (name, ""),
        (
            name,
            f"Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,{made_up('', 32, HEX)}\n\n",
        ),
        (block, "Version: GnuPG v2\n\n"),
    ):
        lines = [f"-----BEGIN {title}-----", *head.splitlines(), *rows]
        lines.append(f"-----END {title}-----")
        for form in (
            '  "{1}\\n" +',
            "// {1}",
            "2026-12-26T10:00:00Z {1}",
            "{0:4} + {1}",
        ) + ("{0:6}\t{1}", "{0:6}→{1}", "> {1}", "+{1}", "{1}"):
            text = "\n".join(form.format(n, x) for n, x in enumerate(lines, 1))
            for shown in (mask(text), json.dumps(mask_values({"content": text}))):
                assert not any(pieces_left(row, shown) for row in rows), form


def test_pass_as_a_name():
    app = made_up("", 16, string.ascii_lowercase)
    for text, secret in (
        ("auth: {{ user: 'me@example.org', pass: '{}' }}", SECRET),
        ("auth: {{ user: 'me@example.org', pass: '{}' }}", app),
        ("  user: me\n  pass: {}\n", SECRET),
        ("{{'pass': '{}'}}", SECRET),
        ("SMTP_PASS={}", app),
        ("DB_PASS={}", app),
        ("tool --pass {}", app),
        ("I changed the password to {} now", SECRET),
        ("webhook_url: https://example.org/{}", SECRET),
    ):
        assert not pieces_left(secret, mask(text.format(secret))), text


def test_masked_json_is_still_json():
    texts = [key for _, key in KEYS] + [t.format(s) for t, s in STATEMENTS]
    for text in texts:
        for around in ("\n{}\n", '"{}"', "\u001b[1m{}\\", "\r\n{}\t", "\x01{}\x02"):
            line = json.dumps({"a": around.replace("{}", text), "b": [text]})
            assert set(json.loads(mask(line))) == {"a", "b"}
            json.loads(json.loads(mask(json.dumps(line))))


def test_a_private_key_with_and_without_its_end():
    rows = [made_up("", 64, ALNUM + "+/", seed) for seed in range(20)]
    name = "RSA PRIVATE" + " KEY"
    block = "PGP PRIVATE" + " KEY BLOCK"
    whole = "\n".join([f"-----BEGIN {name}-----", *rows, f"-----END {name}-----"])
    numbered = "\n".join(f"{n:6}\t{x}" for n, x in enumerate(whole.split("\n")))
    quoted = "> " + whole.replace("\n", "\n> ")
    for text in (
        whole,
        whole[:900],
        whole[:905],
        whole.replace(name, block),
        numbered,
        numbered[:900],
        quoted,
        quoted[:900],
    ):
        for form in (text, json.dumps(text), json.dumps(json.dumps(text))):
            shown = mask(form)
            assert not any(pieces_left(row, shown) for row in rows)


@pytest.mark.parametrize(
    "text",
    [
        "rollout-2026-12-01T10-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000",
        "0199aaaa-bbbb-4ccc-8ddd-eeeeffff0000",
        "~/.claude/projects/-Users-someone-Work-some-project--claude-worktrees-a-b/x.jsonl",
        "commit 361fe41a2c4e6f8091b3d5f7a9c1e3f5071829ab in main",
        "const token = response.accessToken; f({ apiKey: config.apiKey })",
        "token = createAccessToken(user); token: AccessTokenResponse",
        "fetch(url, { credentials: 'include' })",
        '{"token_type": "Bearer", "token_count": 1234567890, "tokens": 45.123456789}',
        'Error: Invalid token: "unexpected end"',
        "-Users-someone-PolicyEngine-policyengine-us-data",
        "chatcmpl-Abc1dEf2gHi3jKl4mNo5pQr6sTu7vW",
        "The token is authentication-related. The password is misunderstanding.",
        "token_file=../../../../../../../../src/TokenHandler.ts",
        "test\tpass\t2m10s\thttps://github.com/o/r/actions/runs/123/job/456",
        "PASS: test_foo, pass: true, status = 'pass', if x: pass",
        '("username", "password", "email")',
        "open http://[::1]:8080/",
        "mysql -u root -p base",
        "| pass | 12/14 tests | and pass: 1243 tests",
        "connect(user=user, password=password); password=None; password: string,",
        "SELECT x FROM t WHERE password = :password",
        "The password is stored in the keychain; it was changed yesterday, too",
        "The password was changed yesterday. Use the password to unlock it",
        "2026-12-26T10:30:45:INFO:started",
        "00:11:22:33:44:55",
        "app.py:12:34:foo:bar_baz",
        "Token: https://example.org/a1b2c3/x",
        "total tokens | 156.2M",
        "2026-12-26-MeetingNotes-Quarterly-Review-v2.pdf",
        "-Users-someone-Documents-GitHub-MyApp",
        "It begins with -----BEGIN CERTIFICATE----- or so",
        "from huggingface_hub import hf_hub_download, hf_token_check",
        "https://localhost:8080/some/page?email=me@example.org",
        "https://localhost:8080",
        "cache_tokens = creation_5m_tokens, input_tokens=cache_creation_1h",
        "max_tokens=4096, tokenizer='unicode61', token_count: 123",
        'api_key = os.environ["SOME_API_KEY"]',
        "export TOKEN=$OTHER_TOKEN; tool --token $TOKEN --password <yours>",
        "security find-generic-password -s name -w | wc -c",
        "The secret is out: the password was changed. Risk-averse task-based disk-full",
        "Mail me@example.org or call 202-555-0143; /Users/someone/file.txt",
        "tests/test_the_quite_long_name_of_a_test_file_for_search_results.py",
        "",
    ],
)
def test_ordinary_text_stays(text):
    assert mask(text) == text


def test_an_odd_sign_in_a_password_changes_nothing():
    for sign in "!#$%()*+,-./:;=?@[]^_{}~":
        for at in range(18):
            secret = SECRET[:at] + sign + SECRET[at + 1 :]
            for shown in (
                json.dumps(mask_values({"password": secret})),
                mask(json.dumps({"password": secret})),
                mask(f"DB_PASSWORD='{secret}'"),
            ):
                assert not pieces_left(secret, shown), secret
            if sign not in ";":
                assert not pieces_left(secret, mask(f"DB_PASSWORD={secret}")), secret


def test_signs_for_the_terminal_in_front_of_a_key():
    for kind, key in KEYS:
        for sign in ("\x1b(B\x1b[m", "\x1b[?25h", "\x1b]0;title\x07", "\x1b[1;32m"):
            for text in (sign + key, json.dumps(sign + key), repr(sign + key)):
                assert not pieces_left(key, mask(f"x {text} y")), (kind, sign)


def test_structures_without_secrets_stay():
    for structure in (
        {"required": ["password", "username", "email"]},
        {"todos": ["Change the password", "Update the docs"]},
        {"password": {"type": "string", "description": "Hashed with SHA256, 2x."}},
        {"pass": "true", "results": {"pass": "12 of 14"}},
        ["pass", "failed"],
        {"tokens": [{"text": "use", "type": "ident"}]},
    ):
        assert mask_values(structure) == structure


def test_a_mention_of_a_private_key_is_no_key():
    begins, ends = (
        "-----BEGIN RSA PRIVATE" + " KEY-----",
        "-----END RSA PRIVATE KEY-----",
    )
    text = f"It looks for {begins} first.\n" + "ordinary words\n" * 40 + ends
    assert mask(text).count("ordinary words") == 40


def test_json_with_odd_contents():
    for line in (
        '{"password": "%s", "n": 1e999}',
        '{"password": "%s", "e": "é \\ud83d x"}',
        '{"passwords": ["%s"], "e": "a\u2028b"}',
        '\ufeff{"passwords": ["%s"]}',
        'folder/x.jsonl:12:{"passwords": ["%s"]}',
    ):
        shown = CliRunner().invoke(cli, ["mask"], input=(line % SECRET).encode())
        assert shown.exit_code == 0 and MASK in shown.output
        assert not pieces_left(SECRET, shown.output)
        json.loads(shown.output[shown.output.index("{") :])


def test_nothing_takes_forever():
    import time

    begins = "-----BEGIN PRIVATE" + " KEY-----\n"
    start = time.process_time()
    for text in (
        "password: " + "-" * 5000 + "!",
        "token=" + "." * 5000 + "OK!",
        "sk-" + "_" * 5000 + "aBc",
        begins * 3000,
        "curl " * 10000,
        "security -a 'x " * 5000,
        "a:b@" * 20000,
        "\\" * 100000,
        "[" * 20000 + "]" * 20000,
        "password" + " " * 100000,
        "eyJ-a " * 20000,
        f"{KEYS[0][1]}\n" * 3000,
        json.dumps({f"{KEYS[0][1]}{n}": 1 for n in range(8000)}),
    ):
        mask(text)
    assert time.process_time() - start < 20


def test_values_under_a_telling_name():
    for structure in (
        {"passwords": [SECRET, "x"]},
        {"secret": {"value": SECRET}},
        {"env": [{"name": "API_KEY", "value": SECRET}]},
        ["Authorization", SECRET],
        ["tool", 5, "--password", SECRET],
        ["curl", "-u", f"me:{SECRET}"],
        {"DB_PASS": SECRET},
        {"secretAccessKey": SECRET},
    ):
        for text in (json.dumps(mask_values(structure)), mask(json.dumps(structure))):
            assert MASK in text and not pieces_left(SECRET, text)
    names = {key: number for number, (_, key) in enumerate(KEYS[:3])}
    assert list(mask_values(names).values()) == [0, 1, 2]
    assert mask_values({"tokens": ("a", 1, 2.5, None)}) == {
        "tokens": ["a", 1, 2.5, None]
    }


def test_json_lines_among_text():
    line = json.dumps({"token_count": 123456789012, "password": SECRET, "é": 1.50})
    twice = f'{{"password": "{SECRET}", "password": "x"}}'
    shown = mask(f"first {KEYS[0][1]}\n{line}\n{twice}\nlast")
    assert not pieces_left(SECRET, shown) and not pieces_left(KEYS[0][1], shown)
    first, middle, _, last = shown.split("\n")
    assert json.loads(middle) == {
        "token_count": 123456789012,
        "password": MASK,
        "é": 1.5,
    }
    assert (first, last) == (f"first {MASK}", "last")
    untouched = '{"a":1.50,  "b": "\\u00e9"}\n'
    assert mask(untouched) == untouched


def test_structures_stay_structures():
    before = {
        "input": {"password": "apple tree", "limit": 5, "path": "/a/b"},
        "argv": ["tool", "--password", SECRET, "file.txt"],
        "text": [f"key {KEYS[0][1]}", None, True],
        "session_id": "0199aaaa-bbbb-4ccc-8ddd-eeeeffff0000",
    }
    after = mask_values(before)
    assert after == {
        "input": {"password": MASK, "limit": 5, "path": "/a/b"},
        "argv": ["tool", "--password", MASK, "file.txt"],
        "text": [f"key {MASK}", None, True],
        "session_id": "0199aaaa-bbbb-4ccc-8ddd-eeeeffff0000",
    }


def test_masking_twice_changes_nothing():
    text = " ".join(key for _, key in KEYS) + " ".join(
        t.format(s) for t, s in STATEMENTS
    )
    assert mask(mask(text)) == mask(text)


def test_the_mask_command():
    key = KEYS[0][1]
    shown = CliRunner().invoke(cli, ["mask"], input=f"a {key} b\nno line end")
    assert (shown.exit_code, shown.output) == (0, f"a {MASK} b\nno line end")
    odd = CliRunner().invoke(cli, ["mask"], input=b"\xff " + key.encode())
    assert odd.exit_code == 0 and not pieces_left(key, odd.output)


# --- The commands, with an index of made-up sessions ---

LONG = made_up("sk-" + "proj-", 156, URLSAFE, 7)


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    from logpile.sync import SyncLimits, sync_sessions

    home = tmp_path / "home"
    folder = home / ".claude" / "projects" / "-made-up"
    folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    sid = "0199aaaa-bbbb-4ccc-8ddd-eeeeffff0000"

    def record(kind, content, n):
        return {
            "type": kind,
            "sessionId": sid,
            "uuid": f"u{n}",
            "timestamp": f"2026-12-01T10:00:0{n}Z",
            "cwd": "/made/up",
            "message": {"role": kind, "id": f"m{n}", "content": content},
        }

    records = [
        # The index keeps 500 characters of the first message and of a command.
        record("user", "walrus " + "word " * 94 + LONG, 1),
        record(
            "assistant",
            [
                {
                    "type": "text",
                    "text": f"penguin {LONG} giraffe password: {SECRET} lemur",
                }
            ],
            2,
        ),
        record(
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "Bash",
                    "input": {"command": "x" * 4960 + f" zebra {LONG}"},
                }
            ],
            3,
        ),
        record(
            "user",
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    # The cut after 5000 characters falls between password and @.
                    "content": f"otter {LONG} ".ljust(4965, "y")
                    + f" postgresql://me:{SECRET}@db.example.org",
                }
            ],
            4,
        ),
    ]
    (folder / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    db = tmp_path / "logpile" / "logpile.db"
    sync_sessions(
        shared_dir=db.parent / "shared",
        db_path=db,
        username="trial",
        machine="x",
        home=home,
        limits=SyncLimits.unlimited(),
    )
    return sid, db


def run(sessions, *words):
    db = sessions[1]
    return CliRunner().invoke(
        cli, [*words, "--db", str(db), "--backend", "local"], catch_exceptions=False
    )


def commands(sid):
    for word in ("walrus", "penguin", "giraffe", "lemur", "zebra", "otter"):
        yield "search", word
        yield "search", "--raw", word
    yield "show", sid


def test_the_commands_show_no_key(sessions):
    sid = sessions[0]
    for words in commands(sid):
        for form in ((), ("--json",)):
            shown = run(sessions, *words, *form)
            assert shown.exit_code == 0
            for secret in (LONG, SECRET):
                assert not pieces_left(secret, shown.output), words
            if form:
                json.loads(shown.output)
    # The index drops very long words by itself, but not a password.
    shown = run(sessions, "search", "lemur").output
    assert sid in shown and f"giraffe password: {MASK} [lemur]" in shown


def test_what_comes_from_the_cloud_is_masked(sessions, monkeypatch):
    from logpile import backup

    class Cloud:
        def __init__(self, url):
            pass

        def search(self, query, limit):
            return [{"session_id": "s", "excerpt": f"walrus {LONG}", "event_index": 1}]

        def session_chunks(self, session_id, limit):
            return [{"session_id": "s", "content": f"walrus {LONG}", "role": "user"}]

    monkeypatch.setattr(backup, "SupabaseArchive", Cloud)
    for words in (("search", "--raw", "walrus"), ("show", "s")):
        for form in ((), ("--json",)):
            shown = CliRunner().invoke(
                cli,
                [*words, *form, "--backend", "cloud", "--db-url", "x"]
                + ["--db", str(sessions[1])],
            )
            assert shown.exit_code == 0 and f"walrus {MASK}" in shown.output
            assert not pieces_left(LONG, shown.output)


def test_the_cloud_search_cuts_after_masking(monkeypatch):
    from contextlib import nullcontext

    from logpile.backup import SupabaseArchive

    # The cut after 600 characters falls between password and @.
    head = " postgresql://me:"
    content = "x" * (600 - len(head) - len(SECRET)) + f"{head}{SECRET}@db.example.org"

    class Connection:
        def execute(self, sql, values):
            assert "left(" not in sql
            return self

        def fetchall(self):
            return [{"session_id": "s", "excerpt": content}]

    monkeypatch.setattr(
        SupabaseArchive, "connect", lambda self: nullcontext(Connection())
    )
    (row,) = SupabaseArchive("x").search("word")
    assert len(row["excerpt"]) <= 600 and not pieces_left(SECRET, row["excerpt"])


def test_random_text_without_a_known_beginning():
    for seed in range(30):
        key = made_up("", 40, ALNUM, seed)
        assert not pieces_left(key, mask(f"it is {key} here"))


def test_a_repository_called_like_a_key_is_masked(sessions):
    from pathlib import Path

    from logpile.db import get_db
    from logpile.search import replace_session_search_index

    sid, db = sessions
    key = KEYS[0][1]
    with get_db(db) as conn:
        conn.execute("UPDATE sessions SET repo_name = ?, project = ?", (key, key))
        # A changed session leaves the search until it is indexed again.
        (path,) = conn.execute("SELECT source_path FROM sessions").fetchone()
        replace_session_search_index(conn, sid, transcript_path=Path(path))
    for form in ((), ("--json",)):
        shown = run(sessions, "search", "penguin", *form)
        assert shown.exit_code == 0 and MASK in shown.output
        assert not pieces_left(key, shown.output)


def test_a_search_for_a_key_doesnt_print_it(sessions):
    shown = run(sessions, "search", SECRET)
    assert shown.exit_code == 0 and sessions[0] in shown.output
    assert MASK in shown.output and not pieces_left(SECRET, shown.output)
    shown = run(sessions, "search", KEYS[0][1], "--json")
    assert json.loads(shown.output)["query"] == MASK


def test_an_excerpt_without_keys_is_the_databases_own():
    from logpile.search import _masked_excerpt

    text = "one two three " * 40 + "Émile's walrus, twice: walrus " + "four five " * 40
    shown = _masked_excerpt('"walrus"', None, text)
    assert "[walrus], twice: [walrus]" in shown and shown.startswith(" … ")


def test_nothing_is_shown_when_masking_fails(sessions, monkeypatch):
    def broken(text):
        raise ValueError(text)

    monkeypatch.setattr(masking, "_ranges", broken)
    for words in commands(sessions[0]):
        for form in ((), ("--json",)):
            shown = run(sessions, *words, *form)
            if words[0] == "show" or "walrus" in words or "penguin" in words:
                assert shown.exit_code == 1
            assert not pieces_left(LONG, shown.output)
            assert "walrus" not in shown.output
    piped = CliRunner().invoke(cli, ["mask"], input=f"text {LONG}")
    assert piped.exit_code == 1 and "text" not in piped.output
