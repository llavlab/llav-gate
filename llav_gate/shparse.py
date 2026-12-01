"""Structural parser for POSIX sh / bash command lines. It never executes anything.

The parser builds a small AST:
  CmdList   [(AndOr, separator)]                 a; b & c
  AndOr     pipelines joined by && / ||
  Pipeline  commands joined by | or |&, optional leading !
  Simple    assignments, words, redirects         FOO=1 cmd arg >out
  Subshell  ( list ) + redirects
  Group     { list; } + redirects
  Compound  if / for / while / until / case / select bodies (all branches kept: control flow is approximated)
  FuncDef   name() body

Words keep their quoting structure as parts so that later stages can tell a literal from a variable, a command
substitution or a glob:
  ('lit', text)            unquoted literal (may contain glob characters)
  ('sq', text)             '...'
  ('ansi', text)           $'...' (escapes decoded)
  ('dq', [parts])          "..." with lit / var / cmdsub / arith inside
  ('var', name, op, arg)   $x, ${x}, ${x:-word}, ${x:?msg}, ${#x}, ...  (arg is a Word or None)
  ('cmdsub', text, CmdList | None)   $( ... ) or ` ... `
  ('arith', text)          $(( ... ))
  ('procsub', '<'|'>', text, CmdList | None)
  ('tilde', user)          leading ~ or ~user
Here-documents are attached to their redirect (Redirect.heredoc = body text, Redirect.heredoc_quoted).
"""
from __future__ import annotations

from dataclasses import dataclass, field

META = set(" \t\n|&;<>()")
RESERVED_START = {"if", "for", "while", "until", "case", "select", "function", "{", "!", "[[", "time"}
SPECIAL_VARS = set("@*#?-$!0123456789")


class ParseError(ValueError):
    pass


@dataclass
class Word:
    parts: list
    raw: str
    line: int = 0

    def literal(self) -> str | None:
        """The word's text if it has no expansions (quotes removed), else None."""
        out = []
        for p in self.parts:
            if p[0] in ("lit", "sq", "ansi"):
                out.append(p[1])
            elif p[0] == "dq":
                for q in p[1]:
                    if q[0] != "lit":
                        return None
                    out.append(q[1])
            else:
                return None
        return "".join(out)

    def is_plain(self, text: str) -> bool:
        """True if the word is exactly this unquoted literal (used for reserved words)."""
        return len(self.parts) == 1 and self.parts[0][0] == "lit" and self.parts[0][1] == text


@dataclass
class Redirect:
    fd: int | None
    op: str            # > >> < << <<- <<< >& <& &> &>> >| <>
    target: Word | None
    heredoc: str | None = None
    heredoc_quoted: bool = False
    line: int = 0


@dataclass
class Simple:
    assigns: list            # [(name, Word | None, append: bool)]
    words: list              # [Word]
    redirects: list          # [Redirect]
    line: int = 0


@dataclass
class Subshell:
    body: "CmdList"
    redirects: list
    line: int = 0


@dataclass
class Group:
    body: "CmdList"
    redirects: list
    line: int = 0


@dataclass
class Compound:
    kind: str                # if | for | while | until | case | select | arith | cond
    bodies: list             # [CmdList]
    words: list              # for-list words, case word + patterns, [[ ]] words
    redirects: list
    var: str | None = None
    line: int = 0


@dataclass
class FuncDef:
    name: str
    body: object
    line: int = 0


@dataclass
class Pipeline:
    cmds: list
    negated: bool = False
    stderr: list = field(default_factory=list)   # per joint: True for |&


@dataclass
class AndOr:
    pipelines: list
    ops: list                 # '&&' / '||' between pipelines


@dataclass
class CmdList:
    items: list               # [(AndOr, sep)]


MAX_TEXT = 200_000


def parse(text: str) -> CmdList:
    if len(text) > MAX_TEXT:
        raise ParseError(f"command text longer than {MAX_TEXT} characters")
    p = _Parser(text)
    lst = p.parse_list(terminators=())
    p.skip_ws(newlines=True)
    if p.pos < len(p.s):
        raise ParseError(f"unexpected {p.s[p.pos:p.pos + 10]!r} at {p.pos}")
    return lst


class _Parser:
    def __init__(self, s: str, line0: int = 1):
        self.s = s
        self.pos = 0
        self.line0 = line0
        self.pending_heredocs: list[Redirect] = []

    # ------------------------------------------------------------------ helpers
    def line(self) -> int:
        return self.line0 + self.s.count("\n", 0, self.pos)

    def peek(self, k: int = 0) -> str:
        i = self.pos + k
        return self.s[i] if i < len(self.s) else ""

    def startswith(self, t: str) -> bool:
        return self.s.startswith(t, self.pos)

    def skip_ws(self, newlines: bool = False):
        while self.pos < len(self.s):
            c = self.s[self.pos]
            if c in " \t":
                self.pos += 1
            elif c == "\\" and self.peek(1) == "\n":
                self.pos += 2
            elif c == "#":
                while self.pos < len(self.s) and self.s[self.pos] != "\n":
                    self.pos += 1
            elif c == "\n" and newlines:
                self.pos += 1
                self.read_heredocs()
            else:
                break

    def read_heredocs(self):
        """Called right after a newline was consumed: read pending here-document bodies."""
        while self.pending_heredocs:
            r = self.pending_heredocs.pop(0)
            delim = r.target.literal() if r.target else ""
            if delim is None:
                delim = r.target.raw.strip("'\"")
            body = []
            while self.pos < len(self.s):
                end = self.s.find("\n", self.pos)
                ln = self.s[self.pos:] if end < 0 else self.s[self.pos:end]
                self.pos = len(self.s) if end < 0 else end + 1
                cmp = ln.lstrip("\t") if r.op == "<<-" else ln
                if cmp == delim:
                    break
                body.append(cmp)
            r.heredoc = "\n".join(body) + ("\n" if body else "")

    def peek_word_text(self) -> str | None:
        """Unquoted literal text of the next word without consuming it (for reserved words)."""
        save = self.pos
        self.skip_ws()
        i = self.pos
        while i < len(self.s) and self.s[i] not in META and self.s[i] not in "'\"\\$`":
            i += 1
        txt = self.s[self.pos:i]
        # a word continuing with quotes/expansions is not a plain reserved word
        if i < len(self.s) and self.s[i] in "'\"\\$`":
            txt = None
        if txt == "" and self.peek() in "{}":
            txt = None
        self.pos = save
        return txt

    def at_terminator(self, terminators) -> bool:
        if not terminators:
            return False
        self.skip_ws()
        c = self.peek()
        if c == "" :
            return True
        if ")" in terminators and c == ")":
            return True
        if ";;" in terminators and self.startswith(";;"):
            return True
        w = self.peek_word_text()
        return w is not None and w in terminators

    def expect_word(self, text: str):
        self.skip_ws(newlines=True)
        w = self.peek_word_text()
        if w != text:
            raise ParseError(f"expected {text!r} at {self.pos}, got {self.s[self.pos:self.pos + 15]!r}")
        self.pos = self.s.index(text, self.pos) + len(text)

    # ------------------------------------------------------------------ grammar
    def parse_list(self, terminators) -> CmdList:
        items = []
        while True:
            self.skip_ws(newlines=True)
            if self.pos >= len(self.s) or self.at_terminator(terminators):
                break
            if self.peek() == ")" and ")" not in terminators:
                raise ParseError(f"unbalanced ) at {self.pos}")
            ao = self.parse_and_or(terminators)
            self.skip_ws()
            sep = ""
            c = self.peek()
            if c == ";" and not self.startswith(";;"):
                sep = ";"
                self.pos += 1
            elif c == "&" and not self.startswith("&&") and not self.startswith("&>"):
                sep = "&"
                self.pos += 1
            elif c == "\n":
                sep = "\n"
            items.append((ao, sep))
            if not sep:
                self.skip_ws()
                if self.pos < len(self.s) and not self.at_terminator(terminators) and self.peek() not in "\n":
                    if self.peek() == ")" and ")" in terminators:
                        break
                    if self.startswith(";;"):
                        break
                    raise ParseError(f"unexpected {self.s[self.pos:self.pos + 10]!r} at {self.pos}")
        return CmdList(items)

    def parse_and_or(self, terminators) -> AndOr:
        pls = [self.parse_pipeline(terminators)]
        ops = []
        while True:
            self.skip_ws()
            if self.startswith("&&") or self.startswith("||"):
                ops.append(self.s[self.pos:self.pos + 2])
                self.pos += 2
                self.skip_ws(newlines=True)
                pls.append(self.parse_pipeline(terminators))
            else:
                break
        return AndOr(pls, ops)

    def parse_pipeline(self, terminators) -> Pipeline:
        self.skip_ws()
        neg = False
        w = self.peek_word_text()
        if w == "!":
            neg = True
            self.pos = self.s.index("!", self.pos) + 1
        if w == "time":
            self.pos = self.s.index("time", self.pos) + 4
            self.skip_ws()
            while self.startswith("-p"):
                self.pos += 2
                self.skip_ws()
        cmds = [self.parse_command(terminators)]
        stderr = []
        while True:
            self.skip_ws()
            if self.startswith("||"):
                break
            if self.startswith("|&"):
                stderr.append(True)
                self.pos += 2
            elif self.peek() == "|":
                stderr.append(False)
                self.pos += 1
            else:
                break
            self.skip_ws(newlines=True)
            cmds.append(self.parse_command(terminators))
        return Pipeline(cmds, neg, stderr)

    def parse_command(self, terminators):
        self.skip_ws()
        ln = self.line()
        c = self.peek()
        if self.startswith("(("):
            end = self._match_double_paren(self.pos + 2)
            text = self.s[self.pos + 2:end]
            self.pos = end + 2
            return Compound("arith", [], [Word([("lit", text)], text, ln)], self.parse_redirects(), line=ln)
        if c == "(":
            self.pos += 1
            body = self.parse_list(terminators=(")",))
            self.skip_ws(newlines=True)
            if self.peek() != ")":
                raise ParseError("unterminated subshell")
            self.pos += 1
            return Subshell(body, self.parse_redirects(), ln)
        w = self.peek_word_text()
        if w == "{":
            self.pos = self.s.index("{", self.pos) + 1
            body = self.parse_list(terminators=("}",))
            self.expect_word("}")
            return Group(body, self.parse_redirects(), ln)
        if w in ("if", "while", "until", "for", "select", "case", "function", "[["):
            return getattr(self, "parse_" + {"[[": "cond"}.get(w, w))()
        return self.parse_simple()

    def _consume_word_literal(self, text):
        self.skip_ws()
        self.pos = self.s.index(text, self.pos) + len(text)

    def parse_if(self):
        ln = self.line()
        self._consume_word_literal("if")
        bodies = [self.parse_list(("then",))]
        self.expect_word("then")
        bodies.append(self.parse_list(("elif", "else", "fi")))
        while True:
            w = self.peek_word_text()
            if w == "elif":
                self._consume_word_literal("elif")
                bodies.append(self.parse_list(("then",)))
                self.expect_word("then")
                bodies.append(self.parse_list(("elif", "else", "fi")))
            elif w == "else":
                self._consume_word_literal("else")
                bodies.append(self.parse_list(("fi",)))
            else:
                break
        self.expect_word("fi")
        return Compound("if", bodies, [], self.parse_redirects(), line=ln)

    def parse_while(self, kind="while"):
        ln = self.line()
        self._consume_word_literal(kind)
        cond = self.parse_list(("do",))
        self.expect_word("do")
        body = self.parse_list(("done",))
        self.expect_word("done")
        return Compound(kind, [cond, body], [], self.parse_redirects(), line=ln)

    def parse_until(self):
        return self.parse_while("until")

    def parse_for(self, kind="for"):
        ln = self.line()
        self._consume_word_literal(kind)
        self.skip_ws()
        words = []
        var = None
        if self.startswith("(("):
            end = self._match_double_paren(self.pos + 2)
            words.append(Word([("lit", self.s[self.pos + 2:end])], self.s[self.pos:end + 2], ln))
            self.pos = end + 2
        else:
            vw = self.parse_word()
            var = vw.literal() if vw else None
            self.skip_ws(newlines=True)
            if self.peek_word_text() == "in":
                self._consume_word_literal("in")
                while True:
                    self.skip_ws()
                    if self.peek() in ";\n" or self.peek() == "":
                        break
                    w = self.parse_word()
                    if w is None:                      # e.g. "for x in f(y)": not shell syntax
                        raise ParseError(f"bad word in for list at {self.pos}")
                    words.append(w)
        self.skip_ws()
        if self.peek() == ";":
            self.pos += 1
        self.expect_word("do")
        body = self.parse_list(("done",))
        self.expect_word("done")
        return Compound(kind, [body], words, self.parse_redirects(), var=var, line=ln)

    def parse_select(self):
        return self.parse_for("select")

    def parse_case(self):
        ln = self.line()
        self._consume_word_literal("case")
        self.skip_ws()
        subject = self.parse_word()
        self.expect_word("in")
        bodies, words = [], [subject]
        while True:
            self.skip_ws(newlines=True)
            if self.peek_word_text() == "esac":
                break
            if self.peek() == "(":
                self.pos += 1
            while True:   # patterns
                self.skip_ws()
                w = self.parse_word()
                if w is None:
                    raise ParseError(f"bad case pattern at {self.pos}")
                words.append(w)
                self.skip_ws()
                if self.peek() == "|":
                    self.pos += 1
                    continue
                break
            if self.peek() != ")":
                raise ParseError("bad case pattern")
            self.pos += 1
            bodies.append(self.parse_list((";;", "esac")))
            self.skip_ws(newlines=True)
            for t in (";;&", ";&", ";;"):
                if self.startswith(t):
                    self.pos += len(t)
                    break
        self.expect_word("esac")
        return Compound("case", bodies, words, self.parse_redirects(), line=ln)

    def parse_function(self):
        ln = self.line()
        self._consume_word_literal("function")
        self.skip_ws()
        nw = self.parse_word()
        self.skip_ws()
        if self.startswith("()"):
            self.pos += 2
        self.skip_ws(newlines=True)
        body = self.parse_command(())
        return FuncDef(nw.literal() or nw.raw, body, ln)

    def parse_cond(self):
        ln = self.line()
        self._consume_word_literal("[[")
        words = []
        while True:
            self.skip_ws()
            if self.startswith("]]"):
                self.pos += 2
                break
            if self.pos >= len(self.s):
                raise ParseError("unterminated [[")
            if self.peek() in "<>()&|":
                op = self.peek()
                if self.s[self.pos:self.pos + 2] in ("&&", "||"):
                    op = self.s[self.pos:self.pos + 2]
                words.append(Word([("lit", op)], op, ln))
                self.pos += len(op)
                continue
            w = self.parse_word()
            if w is None:
                raise ParseError(f"bad word in [[ ]] at {self.pos}")
            words.append(w)
        return Compound("cond", [], words, self.parse_redirects(), line=ln)

    def parse_redirects(self) -> list:
        reds = []
        while True:
            self.skip_ws()
            r = self.try_redirect()
            if r is None:
                break
            reds.append(r)
        return reds

    def try_redirect(self):
        save = self.pos
        ln = self.line()
        fd = None
        i = self.pos
        while i < len(self.s) and self.s[i].isdigit():
            i += 1
        if i > self.pos and i < len(self.s) and self.s[i] in "<>":
            fd = int(self.s[self.pos:i])
            self.pos = i
        elif self.startswith("{") and "}" in self.s[self.pos:self.pos + 20]:
            j = self.s.index("}", self.pos)
            if j + 1 < len(self.s) and self.s[j + 1] in "<>" and self.s[self.pos + 1:j].isidentifier():
                self.pos = j + 1
        op = None
        for cand in ("&>>", "&>", "<<<", "<<-", "<<", ">>", ">&", "<&", ">|", "<>", ">", "<"):
            if self.startswith(cand):
                if cand in ("<", ">") and self.peek(1) == "(":
                    break   # process substitution, not a redirect
                op = cand
                break
        if op is None:
            self.pos = save
            return None
        self.pos += len(op)
        self.skip_ws()
        if op in (">&", "<&") and (self.peek().isdigit() or self.peek() == "-"):
            j = self.pos
            while j < len(self.s) and (self.s[j].isdigit() or self.s[j] == "-"):
                j += 1
            t = self.s[self.pos:j]
            self.pos = j
            return Redirect(fd, op, Word([("lit", t)], t, ln), line=ln)
        target = self.parse_word()
        if target is None:
            raise ParseError(f"redirect {op} without target at {self.pos}")
        r = Redirect(fd, op, target, line=ln)
        if op in ("<<", "<<-"):
            r.heredoc_quoted = any(p[0] in ("sq", "dq") for p in target.parts) or "\\" in target.raw
            self.pending_heredocs.append(r)
        return r

    def parse_simple(self) -> Simple:
        ln = self.line()
        assigns, words, reds = [], [], []
        while True:
            self.skip_ws()
            c = self.peek()
            if c == "" or c in "\n;&|)":
                break
            if c == "(":
                if words and len(words) == 1 and self.startswith("()"):
                    # name() body  -> function definition
                    self.pos += 2
                    self.skip_ws(newlines=True)
                    body = self.parse_command(())
                    return FuncDef(words[0].literal() or words[0].raw, body, ln)
                if words or assigns or reds:
                    raise ParseError(f"unexpected ( at {self.pos}")
                break
            r = self.try_redirect()
            if r is not None:
                reds.append(r)
                continue
            if not words:
                a = self.try_assignment()
                if a is not None:
                    assigns.append(a)
                    continue
            w = self.parse_word()
            if w is None:
                break
            words.append(w)
        if not (assigns or words or reds):
            raise ParseError(f"empty command at {self.pos}: {self.s[self.pos:self.pos + 15]!r}")
        return Simple(assigns, words, reds, ln)

    def try_assignment(self):
        i = self.pos
        if i < len(self.s) and (self.s[i].isalpha() or self.s[i] == "_"):
            j = i
            while j < len(self.s) and (self.s[j].isalnum() or self.s[j] == "_"):
                j += 1
            append = self.s.startswith("+=", j)
            if j < len(self.s) and (self.s[j] == "=" or append):
                name = self.s[i:j]
                self.pos = j + (2 if append else 1)
                if self.peek() == "(":   # array assignment
                    end = self._match_paren(self.pos + 1)
                    txt = self.s[self.pos:end + 1]
                    self.pos = end + 1
                    return (name, Word([("lit", txt)], txt), append)
                if self.pos >= len(self.s) or self.peek() in META:
                    return (name, Word([], ""), append)
                return (name, self.parse_word(), append)
        return None

    # ------------------------------------------------------------------ words
    def parse_word(self) -> Word | None:
        start = self.pos
        ln = self.line()
        parts = []
        buf = []

        def flush():
            if buf:
                parts.append(("lit", "".join(buf)))
                buf.clear()

        first = True
        while self.pos < len(self.s):
            c = self.s[self.pos]
            if c == "(" and buf and buf[-1] in "!@*+?":   # extglob !(x) @(x) ...
                end = self._match_paren(self.pos + 1)
                buf.append(self.s[self.pos:end + 1])
                self.pos = end + 1
                continue
            if c in META:
                if c in "<>" and self.peek(1) == "(" and first:
                    flush()
                    end = self._match_paren(self.pos + 2)
                    text = self.s[self.pos + 2:end]
                    parts.append(("procsub", c, text, _try_parse(text)))
                    self.pos = end + 1
                    first = False
                    continue
                break
            if c == "\\":
                nxt = self.peek(1)
                if nxt == "\n":
                    self.pos += 2
                    continue
                buf.append(nxt)
                self.pos += 2
            elif c == "'":
                flush()
                end = self.s.find("'", self.pos + 1)
                if end < 0:
                    raise ParseError("unterminated single quote")
                parts.append(("sq", self.s[self.pos + 1:end]))
                self.pos = end + 1
            elif c == '"':
                flush()
                self.pos += 1
                parts.append(("dq", self.parse_dq()))
            elif c == "$":
                flush()
                parts.append(self.parse_dollar(in_dq=False))
            elif c == "`":
                flush()
                parts.append(self.parse_backtick())
            elif c == "~" and first and not buf:
                j = self.pos + 1
                while j < len(self.s) and self.s[j] not in META and self.s[j] not in "/'\"$`\\:":
                    j += 1
                parts.append(("tilde", self.s[self.pos + 1:j]))
                self.pos = j
            else:
                if c == "=" and not parts and buf and "".join(buf).isidentifier() and self.peek(1) == "(":
                    buf.append("=")
                    end = self._match_paren(self.pos + 2)
                    buf.append(self.s[self.pos + 1:end + 1])
                    self.pos = end + 1
                    continue
                buf.append(c)
                self.pos += 1
            first = False
        flush()
        if self.pos == start:
            return None
        return Word(parts, self.s[start:self.pos], ln)

    def parse_dq(self) -> list:
        parts, buf = [], []

        def flush():
            if buf:
                parts.append(("lit", "".join(buf)))
                buf.clear()

        while True:
            if self.pos >= len(self.s):
                raise ParseError("unterminated double quote")
            c = self.s[self.pos]
            if c == '"':
                self.pos += 1
                break
            if c == "\\":
                nxt = self.peek(1)
                if nxt in '$`"\\':
                    buf.append(nxt)
                    self.pos += 2
                elif nxt == "\n":
                    self.pos += 2
                else:
                    buf.append(c)
                    self.pos += 1
            elif c == "$":
                flush()
                parts.append(self.parse_dollar(in_dq=True))
            elif c == "`":
                flush()
                parts.append(self.parse_backtick())
            else:
                buf.append(c)
                self.pos += 1
        flush()
        return parts

    def parse_backtick(self):
        self.pos += 1
        out = []
        while True:
            if self.pos >= len(self.s):
                raise ParseError("unterminated backquote")
            c = self.s[self.pos]
            if c == "\\" and self.peek(1) in "`$\\":
                out.append(self.peek(1))
                self.pos += 2
                continue
            if c == "`":
                self.pos += 1
                break
            out.append(c)
            self.pos += 1
        text = "".join(out)
        return ("cmdsub", text, _try_parse(text))

    def parse_dollar(self, in_dq: bool):
        s = self.s
        nxt = self.peek(1)
        if nxt == "'" and not in_dq:
            end = self.pos + 2
            out = []
            while end < len(s) and s[end] != "'":
                if s[end] == "\\" and end + 1 < len(s):
                    out.append(s[end:end + 2])
                    end += 2
                else:
                    out.append(s[end])
                    end += 1
            if end >= len(s):
                raise ParseError("unterminated $'")
            self.pos = end + 1
            return ("ansi", _ansi_decode("".join(out)))
        if nxt == '"' and not in_dq:
            self.pos += 2
            return ("dq", self.parse_dq())
        if s.startswith("$((", self.pos):
            end = self._match_double_paren(self.pos + 3)
            text = s[self.pos + 3:end]
            self.pos = end + 2
            return ("arith", text)
        if nxt == "(":
            end = self._match_paren(self.pos + 2)
            text = s[self.pos + 2:end]
            self.pos = end + 1
            return ("cmdsub", text, _try_parse(text))
        if nxt == "{":
            end = self._match_brace(self.pos + 2)
            inner = s[self.pos + 2:end]
            self.pos = end + 1
            return _parse_param(inner)
        if nxt and (nxt.isalpha() or nxt == "_"):
            j = self.pos + 1
            while j < len(s) and (s[j].isalnum() or s[j] == "_"):
                j += 1
            name = s[self.pos + 1:j]
            self.pos = j
            return ("var", name, None, None)
        if nxt and nxt in SPECIAL_VARS:
            self.pos += 2
            return ("var", nxt, None, None)
        self.pos += 1
        return ("lit", "$")

    # balanced scanners (quote aware)
    def _match_paren(self, i: int) -> int:
        """Index of the ')' closing a '(' whose content starts at i."""
        depth = 1
        s = self.s
        while i < len(s):
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "'":
                j = s.find("'", i + 1)
                if j < 0:
                    raise ParseError("unterminated quote in $( )")
                i = j + 1
                continue
            if c == '"':
                i = self._skip_dq(i + 1)
                continue
            if c == "`":
                j = i + 1
                while j < len(s) and s[j] != "`":
                    j += 2 if s[j] == "\\" else 1
                i = j + 1
                continue
            if c == "#" and (i == 0 or s[i - 1] in " \t\n;"):
                j = s.find("\n", i)
                i = len(s) if j < 0 else j
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        raise ParseError("unbalanced (")

    def _match_double_paren(self, i: int) -> int:
        depth = 0
        s = self.s
        while i < len(s):
            if s[i] == "(":
                depth += 1
            elif s[i] == ")":
                if depth == 0 and s.startswith("))", i):
                    return i
                depth -= 1
            i += 1
        raise ParseError("unbalanced ((")

    def _skip_dq(self, i: int) -> int:
        s = self.s
        while i < len(s):
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == '"':
                return i + 1
            if c == "$" and i + 1 < len(s) and s[i + 1] == "(":
                i = self._match_paren(i + 2) + 1
                continue
            if c == "`":
                j = i + 1
                while j < len(s) and s[j] != "`":
                    j += 2 if s[j] == "\\" else 1
                i = j + 1
                continue
            i += 1
        raise ParseError("unterminated double quote")

    def _match_brace(self, i: int) -> int:
        depth = 1
        s = self.s
        while i < len(s):
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if c == "'":
                j = s.find("'", i + 1)
                i = (j + 1) if j >= 0 else len(s)
                continue
            if c == '"':
                i = self._skip_dq(i + 1)
                continue
            if c == "$" and i + 1 < len(s) and s[i + 1] == "(":
                i = self._match_paren(i + 2) + 1
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i
            i += 1
        raise ParseError("unbalanced ${")


def _try_parse(text: str):
    try:
        return parse(text)
    except ParseError:
        return None


def _ansi_decode(t: str) -> str:
    try:
        return bytes(t, "utf-8").decode("unicode_escape")
    except Exception:
        return t


def _parse_param(inner: str):
    """${...} content -> ('var', name, op, arg Word | None)."""
    if inner.startswith("#") and len(inner) > 1:
        return ("var", inner[1:], "#len", None)
    if inner.startswith("!"):
        return ("var", inner[1:], "indirect", None)
    j = 0
    if inner[:1] in SPECIAL_VARS:
        j = 1
    else:
        while j < len(inner) and (inner[j].isalnum() or inner[j] == "_"):
            j += 1
    name = inner[:j]
    rest = inner[j:]
    if rest.startswith("["):
        k = rest.find("]")
        name += rest[:k + 1]
        rest = rest[k + 1:]
    if not rest:
        return ("var", name, None, None)
    for op in (":-", ":=", ":?", ":+", "##", "%%", "//", "-", "=", "?", "+", "#", "%", "/", "^^", ",,", "^", ",", ":"):
        if rest.startswith(op):
            argtxt = rest[len(op):]
            p = _Parser(argtxt)
            try:
                w = p.parse_word_all()
            except ParseError:
                w = Word([("lit", argtxt)], argtxt)
            return ("var", name, op, w)
    return ("var", name, "?unknown", Word([("lit", rest)], rest))


def _parse_word_all(self) -> Word:
    """Parse the whole remaining text as one word (spaces kept as literals): used for ${x:-default words}."""
    parts = []
    start = self.pos
    while self.pos < len(self.s):
        if self.s[self.pos] in " \t":
            parts.append(("lit", self.s[self.pos]))
            self.pos += 1
            continue
        save = self.pos
        w = self.parse_word()
        if w is None:
            parts.append(("lit", self.s[save]))
            self.pos = save + 1
        else:
            parts.extend(w.parts)
    return Word(parts, self.s[start:])


_Parser.parse_word_all = _parse_word_all


# ---------------------------------------------------------------------- walking helpers

def iter_simple(node, depth=0):
    """Yield every Simple command in a node tree (including inside subshells, groups, compound bodies; NOT inside
    command substitutions, which callers handle explicitly)."""
    if isinstance(node, CmdList):
        for ao, _ in node.items:
            yield from iter_simple(ao, depth)
    elif isinstance(node, AndOr):
        for pl in node.pipelines:
            yield from iter_simple(pl, depth)
    elif isinstance(node, Pipeline):
        for c in node.cmds:
            yield from iter_simple(c, depth)
    elif isinstance(node, Simple):
        yield node
    elif isinstance(node, (Subshell, Group)):
        yield from iter_simple(node.body, depth)
    elif isinstance(node, Compound):
        for b in node.bodies:
            yield from iter_simple(b, depth)
    elif isinstance(node, FuncDef):
        yield from iter_simple(node.body, depth)


def word_cmdsubs(w: Word):
    """Command / process substitutions inside a word: [(text, CmdList | None)]."""
    out = []

    def walk(parts):
        for p in parts:
            if p[0] in ("cmdsub",):
                out.append((p[1], p[2]))
            elif p[0] == "procsub":
                out.append((p[2], p[3]))
            elif p[0] == "dq":
                walk(p[1])
            elif p[0] == "var" and p[3] is not None:
                walk(p[3].parts)
    walk(w.parts)
    return out


def has_glob(w: Word) -> bool:
    return any(p[0] == "lit" and any(ch in p[1] for ch in "*?[") for p in w.parts)
