<First or later> review of `<repo>` in the current directory: <one line: what it is, its language and main libraries>.
Read-only: do not change any file. Read the exact diff `<base>..<head>` and the source around it. Scope: <directories and files>. Ignore <vendored and generated files>.

Look for bugs, security problems, missing checks, unsafe handling of input, and missing tests. Do not write exploits or contact live systems. If part of the job is out of scope for you, say what you left out and finish the rest.

INTENT: <what was asked for, in one paragraph>. Say separately where the change does less than that, more than that, or reads it differently.

<Later rounds only, PART 1>
PART 1. Earlier findings, one line each, and what was changed for each. Decide whether each is closed, partly closed or open, and whether its fix introduced a new problem.
<review-id/ID, such as login-r1/F1> <what was wrong> | <the fix, naming file::function> | <the test that covers it>

PART 2. Look hardest at:
- <each place the change touches a boundary: cancellation, a second read, a retry, a path a fix skipped>

ROOT CAUSE. For each finding give the property the code must hold on every path (`invariant`), why the code allows the whole class of defect and not only this input (`root_cause`), and every place in scope where the same cause shows up (`instances`). The `fix` makes the property hold on every path; one more case in a list is not a fix. A verdict is `closed` only when its property holds for every input in scope; otherwise `gap_root_cause` says which class of inputs is left and what closes it. If the code lacks a concept (one value worked out in several places, two owners of one state), name it.

ORDINARY USE. For each finding, `ordinary_trigger` says who reaches it doing what normal work: a person using the product as intended, a retry, a second run, a crash part-way. If only a deliberate attacker, a contrived sequence or two unrelated faults together reach it, write `none`, give it severity `low` and one sentence. Where facing attackers is this code's job (sign-in, permissions, parsing untrusted input), an attack is ordinary use.

INTENDED BEHAVIOR, not a finding: <what looks like a bug and is not>.

SETTLED DECISIONS. Report only where the code departs from them:
1. <decision>

For each finding: file and line, the line or lines there copied word for word into `quote`, a concrete failure, the evidence you read, a fix, and how sure you are. Say plainly where an area looks correct.
