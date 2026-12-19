"""Regression tests: load definitions only; never run the update entry point."""

import errno
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest


SOURCE = (Path(__file__).resolve().parents[1] / "aggiorna").read_text()
MARKER = "#== Cleanup:"
assert SOURCE.count(MARKER) == 1
DEFINITIONS = SOURCE.split(MARKER, 1)[0]
BASH = shutil.which("bash")


class PromptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="debbasedup-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("AGGIORNA_DEBUG", "BASH_ENV", "ENV", "SUDO_PID")
            and not key.startswith("BASH_FUNC_")
        }
        self.env.update(
            PATH=f"{self.bin}{os.pathsep}{os.defpath}",
            TMPDIR=str(self.root),
            TEST_ROOT=str(self.root),
            TERM="xterm-256color",
        )
        # Fail closed if any test accidentally reaches a real system command.
        for name in (
            "sudo", "apt-get", "apt", "dpkg", "dpkg-query", "flatpak", "curl",
            "systemctl", "busctl", "cromup",
        ):
            self.command(
                name,
                'printf "FORBIDDEN: %s\\n" "$0" >> "$TEST_ROOT/forbidden"\nexit 97',
            )

    def tearDown(self):
        self.assertFalse((self.root / "forbidden").exists(),
                         "A test reached an unmocked system command")

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + textwrap.dedent(body) + "\n")
        path.chmod(0o700)
        return path

    def script(self, body):
        return DEFINITIONS + """
PROMPT_TICKS=2
QUIET_TICKS=5
""" + textwrap.dedent(body)

    def bash(self, body, input=""):
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", self.script(body)],
            input=input, capture_output=True, text=True, env=self.env, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def terminal(self, body, answers):
        """Reply through a real PTY only after each prompt becomes visible."""
        pid, master = pty.fork()
        if pid == 0:
            os.execve(BASH, [BASH, "--noprofile", "--norc", "-c",
                            self.script(body)], self.env)
        output = bytearray()
        answered = 0
        search_from = 0
        deadline = time.monotonic() + 8
        try:
            while time.monotonic() < deadline:
                readable, _, _ = select.select([master], [], [], 0.1)
                if not readable:
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)
                if answered < len(answers):
                    prompt, reply = answers[answered]
                    pos = output.find(prompt.encode(), search_from)
                    if pos >= 0 and b"\x1b[?25h" in output[pos:]:
                        # No redraw may overwrite the visible question while
                        # the command waits; no answer should be synthesized.
                        readable, _, _ = select.select([master], [], [], 0.25)
                        if readable:
                            extra = os.read(master, 65536)
                            output.extend(extra)
                            self.fail(f"Output changed before answering: {extra!r}")
                        os.write(master, reply.encode())
                        answered += 1
                        search_from = len(output)
            else:
                self.fail(f"Terminal test timed out: {output.decode(errors='replace')}")
            _, status = os.waitpid(pid, 0)
            pid = None
            self.assertEqual(os.waitstatus_to_exitcode(status), 0,
                             output.decode(errors="replace"))
            self.assertEqual(answered, len(answers),
                             output.decode(errors="replace"))
            return output.decode(errors="replace")
        finally:
            if pid is not None:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.waitpid(pid, 0)
            os.close(master)

    def test_recognizes_prompt_formats(self):
        prompts = [
            "Continue? [y/N]", "Perform operation? [Y|n]: ",
            "\x1b[33mContinue? [y/N]\x1b[0m", "Press ENTER to continue",
            "Premi INVIO per continuare", "PRESS RETURN", "Hit any key",
            "Premere il tasto INVIO", "Seleziona un'opzione:",
            "\x1b[2K\rChoose: ", "Choice: ", "Scelta: ", "Password:",
            "\x1b]8;;https://example.invalid\x1b\\Continue?\x1b]8;;\x1b\\",
            "\x1b]0;title\x07Continue?\x1b[0m\r",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.bash(f"is_question {shlex.quote(prompt)}")

    def test_progress_and_blank_lines_are_not_questions(self):
        for text in ("", "   ", "\x1b[0m", "Downloading 15%", "Resolving...",
                     "Running transaction", "[1/2] Updating package 100%"):
            with self.subTest(text=text):
                self.bash(f"! is_question {shlex.quote(text)}")

    def test_normalizes_redraws_and_ignores_blank_lines(self):
        output = self.bash(r"""
            text=$'Downloading 10%\r\e[2KPremi INVIO\e[0m\r'
            clean_prompt_line text
            printf '%s\n' "$text"
            last_line=''
            remember_prompt_line $'\e[33mContinue? [y/N]\e[0m' last_line
            remember_prompt_line '' last_line
            remember_prompt_line $' \e[0m\r' last_line
            printf '%s\n' "$last_line"
            remember_prompt_line 'Downloading 15%' last_line
            printf '%s\n' "$last_line"
        """)
        self.assertEqual(output.splitlines(),
                         ["Premi INVIO", "Continue? [y/N]", "Downloading 15%"])

    def test_partial_prompt_keeps_context_without_duplicate_display(self):
        output = self.bash(r"""
            log=$TEST_ROOT/context.log
            printf 'Warning: keep the device connected\n' > "$log"
            pending='Continue? [y/N] '; stall=0; asking=0; last_line=''
            poll_prompt Test pending stall asking last_line "$log"
            (( asking == 0 )) || exit 1
            poll_prompt Test pending stall asking last_line "$log"
            (( asking == 1 )) || exit 2
            [[ -z $pending ]] || exit 3
            [[ $(wc -l < "$log") == 2 ]] || exit 4
            poll_prompt Test pending stall asking last_line "$log"
        """)
        self.assertIn("Warning: keep the device connected", output)
        self.assertIn("Continue? [y/N]", output)
        self.assertEqual(output.count("the command is asking:"), 1)
        self.assertIn("\a", output)          # una domanda vera si deve sentire

    def test_fallback_shows_unknown_menu_without_assuming_a_question(self):
        output = self.bash(r"""
            log=$TEST_ROOT/menu.log
            printf 'Choose a provider\n  1. Alpha\n  2. Beta\n' > "$log"
            pending=''; stall=0; asking=0; last_line='  2. Beta'
            for ((n=1; n<QUIET_TICKS; n++)); do
                poll_prompt Test pending stall asking last_line "$log"
                (( asking == 0 )) || exit 1
            done
            poll_prompt Test pending stall asking last_line "$log"
            (( asking == 1 ))
        """)
        for text in ("Choose a provider", "1. Alpha", "2. Beta", "otherwise wait"):
            self.assertIn(text, output)
        self.assertNotIn("the command is asking:", output)
        # un comando lento ma sano non deve suonare come un allarme
        self.assertNotIn("\a", output)

    def test_silent_command_fallback_leaves_stdin_untouched(self):
        output = self.bash(r"""
            pending=''; stall=$(( QUIET_TICKS - 1 )); asking=0; last_line=''
            poll_prompt Test pending stall asking last_line /dev/null
            IFS= read -r answer
            [[ $answer == untouched ]]
        """, input="untouched\n")
        self.assertIn("no output available yet", output)

    def test_display_removes_captured_terminal_controls(self):
        output = self.bash(r"""
            ask_begin Test $'\e[2J\e[HWarning\n\e[33mContinue? [y/N]\e[0m\n\n'
        """)
        self.assertIn("Warning", output)
        self.assertIn("Continue? [y/N]", output)
        self.assertNotIn("\x1b[2J", output)
        self.assertNotIn("\x1b[H", output)
        self.assertNotIn("\x1b[33m", output)

    def test_run_step_handles_colored_enter_prompt_and_function_hook(self):
        output = self.terminal(r"""
            mock_hook() {
                printf '\e[33mPremi INVIO per continuare\e[0m\n\n'
                IFS= read -r answer
                printf 'ANSWER=<%s>\n' "$answer" >> "$TEST_ROOT/answers"
            }
            run_step Test-step mock_hook
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("Premi INVIO per continuare", "\n")])
        self.assertIn("the command is asking:", output)
        self.assertIn("ANSWER=<>", (self.root / "answers").read_text())

    def test_run_step_external_hook_and_menu_fallback(self):
        self.command("mock-hook", """
            printf 'Choose a provider\\n  1. Alpha\\n  2. Beta\\n'
            IFS= read -r answer
            printf 'ANSWER=<%s>\\n' "$answer" >> "$TEST_ROOT/answers"
        """)
        output = self.terminal("""
            run_step Test-menu mock-hook
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("2. Beta", "2\n")])
        self.assertIn("otherwise wait", output)
        self.assertIn("ANSWER=<2>", (self.root / "answers").read_text())

    def test_apt_conffile_prompt_on_stderr(self):
        """Il conffile di dpkg esce su stderr, che run_apt manda nel log e non
        nella pipe: se il rilevatore guarda solo la pipe, la domanda non si vede
        mai. DEBIAN_FRONTEND=noninteractive zittisce debconf, non questa."""
        self.command("mock-apt", r"""
            printf 'pmstatus:base-files:10:Unpacking\n'
            printf 'Configuration file /etc/foo.conf\n' >&2
            printf '  ==> Modified (by you or by a script) since installation.\n' >&2
            printf '  ==> Package distributor has shipped an updated version.\n' >&2
            printf '*** foo.conf (Y/I/N/O/D/Z) [default=N] ? ' >&2
            IFS= read -r answer
            printf 'ANSWER=<%s>\n' "$answer" >> "$TEST_ROOT/answers"
            printf 'pmstatus:base-files:100:Done\n'
        """)
        output = self.terminal("""
            run_apt Test-conffile Install 1 0 300 300 1000 mock-apt
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("(Y/I/N/O/D/Z)", "N\n")])
        self.assertIn("the command is asking:", output)
        # le opzioni stanno nelle righe sopra la domanda: senza contesto non si
        # puo' rispondere
        self.assertIn("Package distributor has shipped an updated version", output)
        self.assertIn("ANSWER=<N>", (self.root / "answers").read_text())

    def test_apt_partial_prompt_on_the_pipe(self):
        """Domanda lasciata a meta' riga sullo stdout, che finisce nella pipe."""
        self.command("mock-apt", r"""
            printf 'dlstatus:1:10:Getting file\n'
            printf '\033[33mDo you want to continue? [Y/n]\033[0m '
            IFS= read -r answer
            printf 'ANSWER=<%s>\n' "$answer" >> "$TEST_ROOT/answers"
            printf 'pmstatus:base-files:100:Done\n'
        """)
        output = self.terminal("""
            run_apt Test-pipe Install 1 0 300 300 1000 mock-apt
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("Do you want to continue? [Y/n]", "y\n")])
        self.assertIn("the command is asking:", output)
        self.assertIn("ANSWER=<y>", (self.root / "answers").read_text())

    def test_apt_progress_resumes_after_the_answer(self):
        self.command("mock-apt", r"""
            printf 'Do you want to continue? [Y/n] '
            IFS= read -r answer
            printf 'pmstatus:base-files:50:Unpacking base-files\n'
            printf 'pmstatus:base-files:100:Done\n'
        """)
        output = self.terminal("""
            run_apt Test-progress Install 1 0 300 300 1000 mock-apt
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("Do you want to continue? [Y/n]", "y\n")])
        self.assertIn("Install 100%", output)

    def test_flatpak_update_and_remove_prompts(self):
        self.command("flatpak", r"""
            [[ $1 == info ]] && exit 0     # il ref c'e' ancora
            printf '\033[33mPress ENTER to continue\033[0m\n\n'
            IFS= read -r answer
            printf 'ANSWER=<%s>\n' "$answer" >> "$TEST_ROOT/answers"
            printf '100%%\n'
        """)
        for mode in ("update", "remove"):
            with self.subTest(mode=mode):
                self.terminal(f"""
                    run_flatpak Test-flatpak {mode} 0 1000 org.example.Mock
                    (( steps_ok == 1 && steps_fail == 0 ))
                """, [("Press ENTER to continue", "\n")])
        self.assertEqual(
            (self.root / "answers").read_text().count("ANSWER=<>"), 2)

    def test_failed_commands_remain_failed(self):
        # "mock failure" non somiglia a uno stato rotto: apt_looks_broken deve
        # restare zitto, o il test finirebbe dentro la riparazione automatica.
        self.command("mock-fail", "printf 'mock failure\\n' >&2\nexit 7")
        self.bash("""
            run_step Test-fail mock-fail
            run_apt Test-apt-fail Install 1 0 300 300 1000 mock-fail
            (( steps_ok == 0 && steps_fail == 2 ))
        """)

    # Testi veri: apt 2.6.2 e 3.0.4, repo con indici gia' scaricati e chiave
    # cambiata (rc=0), e repo senza indici precedenti (rc=100).
    APT_26_OLD_LISTS = (
        "W: An error occurred during the signature verification. The repository is "
        "not updated and the previous index files will be used. GPG error: "
        "http://deb.example.org/debian bookworm-backports InRelease: The following "
        "signatures couldn't be verified because the public key is not available: "
        "NO_PUBKEY 6ED0E7B82643E131\\n"
        "W: Failed to fetch http://deb.example.org/debian/dists/bookworm-backports/InRelease  "
        "The following signatures couldn't be verified\\n"
        "W: Some index files failed to download. They have been ignored, or old ones "
        "used instead.\\n")
    APT_30_OLD_LISTS = (
        "W: An error occurred during the signature verification. The repository is "
        "not updated and the previous index files will be used. OpenPGP signature "
        "verification failed: http://deb.example.org/debian trixie-backports InRelease: "
        "Sub-process /usr/bin/sqv returned an error code (1), error message is: "
        "Missing key 4CB50190207B4758A3F73A796ED0E7B82643E131\\n")
    APT_NO_OLD_LISTS = (
        "W: GPG error: https://vendor.example.com:8443/apt stable InRelease: "
        "The following signatures couldn't be verified: NO_PUBKEY 6ED0E7B82643E131\\n"
        "E: The repository 'https://vendor.example.com:8443/apt stable InRelease' is "
        "not signed.\\n")

    def plan_with_update_output(self, text, update_rc):
        self.command("sudo", f"""
            for arg; do
                [[ $arg == update ]] && {{ printf '%b' {text!r}; exit {update_rc}; }}
            done
            exit 0
        """)
        self.command("flatpak", "exit 0")
        return self.bash("""
            plan_phase
            printf 'REPO=<%s>\\n' "${UNVERIFIED_REPOS[@]}"
            report_unverified_repos
            printf 'FAIL=%d\\n' "$steps_fail"
        """)

    def test_rotated_key_with_old_lists_is_reported_although_apt_exits_0(self):
        for text, repo in (
                (self.APT_26_OLD_LISTS, "http://deb.example.org/debian bookworm-backports"),
                (self.APT_30_OLD_LISTS, "http://deb.example.org/debian trixie-backports")):
            output = self.plan_with_update_output(text, 0)
            self.assertIn(f"REPO=<{repo}>", output)
            self.assertIn("not refreshed: 1", output)
            self.assertIn("FAIL=1", output)

    def test_unsigned_repo_is_named_once_and_port_survives(self):
        output = self.plan_with_update_output(self.APT_NO_OLD_LISTS, 100)
        self.assertEqual(output.count("REPO=<"), 1)
        self.assertIn("REPO=<https://vendor.example.com:8443/apt stable>", output)

    def test_clean_update_reports_nothing(self):
        output = self.plan_with_update_output(
            "Hit:1 http://deb.example.org/debian trixie InRelease\\n", 0)
        self.assertNotIn("not refreshed", output)
        self.assertIn("FAIL=0", output)

    def test_signature_handling_never_disables_the_check(self):
        for word in ("allow-unauthenticated", "AllowInsecureRepositories",
                     "AllowDowngradeToInsecureRepositories", "trusted=yes"):
            self.assertNotIn(word, SOURCE)

    def test_kept_back_packages_are_not_a_broken_state(self):
        log = self.root / "apt.log"
        log.write_text("The following packages have been kept back:\n  libfoo\n"
                       "0 upgraded, 0 newly installed, 0 to remove and 1 not upgraded.\n")
        self.bash(f'! apt_looks_broken "{log}"')

    def test_flatpak_delta_retry(self):
        """Flathub manda delta statici fuori misura e il pull muore a meta': quel
        ref va rilanciato con --no-static-deltas, una volta sola."""
        self.command("flatpak", """
            [[ $1 == info ]] && exit 0        # gia' installato: si aggiorna
            printf '%s\\n' "$*" >> "$TEST_ROOT/flatpak-args"
            if [[ $* != *--no-static-deltas* ]]; then
                printf 'Decompressed delta part exceeds configured limit\\n'
                exit 1
            fi
            printf '100%%\\n'
        """)
        self.bash("""
            run_flatpak Test-delta update 0 1000 org.example.Mock
            (( steps_ok == 1 && steps_fail == 0 ))
        """)
        args = (self.root / "flatpak-args").read_text().splitlines()
        self.assertEqual(len(args), 2, args)
        self.assertNotIn("--no-static-deltas", args[0])
        self.assertIn("--no-static-deltas", args[1])

    def test_reboot_reason_from_a_newer_kernel(self):
        self.command("dpkg-query", r"""
            printf 'linux-image-99.0.0-1-amd64\n'
        """)
        output = self.bash("""
            detect_reboot_needed || true
            printf '%s\\n' "${REBOOT_REASONS[@]}"
        """)
        self.assertIn("new kernel installed: 99.0.0-1-amd64", output)

    def test_no_reboot_reason_when_the_running_kernel_is_the_newest(self):
        """Un avviso di riavvio che compare sempre e' un avviso che si impara a
        ignorare: qui il kernel installato e' quello in esecuzione."""
        self.command("dpkg-query", r"""
            printf 'linux-image-%s\n' "$(uname -r)"
        """)
        output = self.bash("""
            detect_reboot_needed || true
            printf '%s\\n' "${REBOOT_REASONS[@]}"
        """)
        self.assertNotIn("new kernel installed", output)

    def test_debug_diary_records_every_step(self):
        """Senza diario, di uno stallo non resta traccia: e' cosi' che su Fedora
        era rimasto invisibile per settimane."""
        self.command("mock-hook", "printf 'output del passo\\n'")
        self.bash("""
            DEBUG_DIR=$TEST_ROOT/diario
            mkdir -p "$DEBUG_DIR"
            run_step Test-diario mock-hook
            (( steps_ok == 1 ))
        """)
        diary = (self.root / "diario" / "diario.txt").read_text()
        self.assertIn("inizio: Test-diario", diary)
        self.assertIn("fine:   Test-diario", diary)
        # l'output del passo, che di norma viene buttato, qui resta
        kept = (self.root / "diario" / "Test-diario.log").read_text()
        self.assertIn("output del passo", kept)

    def test_script_questions_never_use_read_p(self):
        """`read -p` stampa il prompt solo se il *suo* stdin e' un terminale, e
        lo manda su stderr: con lo stdin su una pipe la domanda sparisce mentre
        il read continua ad aspettare. Qui lo stdout e' una pipe e la domanda
        deve comparire lo stesso."""
        code = "\n".join(l for l in DEFINITIONS.splitlines()
                         if not l.lstrip().startswith("#"))
        for forbidden in ("read -r -p", "read -p"):
            self.assertNotIn(forbidden, code,
                             f"{forbidden} e' tornato in un prompt dello script")
        output = self.bash("""
            ask_yes_no "Accetti e vuoi continuare?" && echo SI || echo NO
        """, input="y\n")
        self.assertIn("Accetti e vuoi continuare?", output)
        self.assertIn("SI", output)

    def test_flatpak_update_list_survives_a_new_runtime(self):
        """Quando un'app passa a un runtime non ancora installato, `flatpak
        update` prima di elencare qualsiasi cosa chiede se installarlo; in fase
        di sola lettura nessuno risponde e l'elenco intero viene abortito. Visto
        sul campo sul gemello Fedora il 12 set 2026: KTorrent chiedeva
        org.kde.Platform 6.11 e il passo diceva "nothing to do", verde, con
        dodici aggiornamenti in coda. Flatpak e' lo stesso di qua e di la'."""
        self.command("flatpak", r"""
            if [[ $1 == remote-ls ]]; then
                printf 'app/com.brave.Browser/x86_64/stable
'
                printf 'app/org.kde.ktorrent/x86_64/stable
'
                printf 'runtime/org.kde.Platform/x86_64/6.10
'
                printf 'app/com.brave.Browser/x86_64/stable
'   # doppione: un ref in due remoti
                exit 0
            fi
            # la via che faceva domande: nessuno risponde, l'elenco muore qui
            printf 'Required runtime for org.kde.ktorrent/x86_64/stable found in remote flathub
'
            printf 'Do you want to install it? [Y/n]: '
            IFS= read -r _answer
            printf 'error: requires the runtime org.kde.Platform/x86_64/6.11
' >&2
            exit 1
        """)
        output = self.bash("""
            flatpak_refs update
            printf 'LABEL=<%s>\n' "$(ref_label runtime/org.kde.Platform/x86_64/6.10)"
            printf 'LABEL=<%s>\n' "$(ref_label app/com.brave.Browser/x86_64/stable)"
        """)
        self.assertEqual(
            [line for line in output.splitlines() if not line.startswith("LABEL=")],
            ["app/com.brave.Browser/x86_64/stable",
             "app/org.kde.ktorrent/x86_64/stable",
             "runtime/org.kde.Platform/x86_64/6.10"])
        self.assertIn("LABEL=<org.kde.Platform 6.10>", output)
        self.assertIn("LABEL=<com.brave.Browser>", output)

    def test_flatpak_update_list_includes_end_of_life_runtimes(self):
        """Senza `--all` remote-ls nasconde i ref a fine vita, che pero'
        continuano a ricevere commit. Il caso reale, sul gemello Fedora
        (5 ott 2026): Discover mostrava freedesktop Platform 24.08 e i suoi
        GL.default, `aggiorna` no. Con `--all` arrivano anche le estensioni,
        che vanno scartate."""
        self.command("flatpak", r"""
            [[ $1 == remote-ls ]] || exit 1
            printf 'app/com.brave.Browser/x86_64/stable\n'
            if [[ " $* " == *" --all "* || " $* " == *" -a "* ]]; then
                printf 'runtime/org.freedesktop.Platform.GL.default/x86_64/24.08\n'
                printf 'runtime/org.freedesktop.Platform.Locale/x86_64/24.08\n'
                printf 'runtime/org.freedesktop.Platform/x86_64/24.08\n'
                printf 'runtime/org.freedesktop.Platform.Debug/x86_64/24.08\n'
                printf 'runtime/com.brave.Browser.Locale/x86_64/stable\n'
            fi
        """)
        output = self.bash("flatpak_refs update")
        self.assertEqual(
            output.splitlines(),
            ["app/com.brave.Browser/x86_64/stable",
             "runtime/org.freedesktop.Platform.GL.default/x86_64/24.08",
             "runtime/org.freedesktop.Platform/x86_64/24.08"])

    def test_flatpak_remove_skips_refs_already_taken_with_their_runtime(self):
        """Togliere org.kde.Platform 6.10 si porta via anche la sua .Locale,
        che pero' e' piu' avanti nell'elenco: al suo turno flatpak diceva "No
        installed refs found" e il passo finiva rosso dopo aver fatto tutto
        (caso reale, 15 ott 2026)."""
        self.command("flatpak", r"""
            state="$TEST_ROOT/installed"
            [[ -e $state ]] || printf 'runtime/org.kde.Platform/x86_64/6.10\nruntime/org.kde.Platform.Locale/x86_64/6.10\n' >"$state"
            if [[ $1 == info ]]; then grep -qxF "$2" "$state"; exit; fi
            [[ $1 == uninstall ]] || exit 1
            ref=${!#}
            printf '%s\n' "$ref" >> "$TEST_ROOT/uninstalled"
            grep -qxF "$ref" "$state" || {
                printf 'error: No installed refs found for %s\n' "$ref" >&2; exit 1; }
            # come flatpak: il runtime se ne va con le sue estensioni
            grep -vF "${ref%/*/*}" "$state" >"$state.new"; mv "$state.new" "$state"
            printf 'Uninstall complete.\n'
        """)
        self.bash("""
            run_flatpak Test-unused remove 0 1000 \
                runtime/org.kde.Platform/x86_64/6.10 \
                runtime/org.kde.Platform.Locale/x86_64/6.10
            (( steps_ok == 1 && steps_fail == 0 ))
        """)
        self.assertEqual(
            (self.root / "uninstalled").read_text().splitlines(),
            ["runtime/org.kde.Platform/x86_64/6.10"])

    def test_flatpak_update_list_includes_missing_extensions(self):
        """remote-ls vede solo cio' che e' installato. Sul gemello Fedora OBS
        passato a freedesktop 26.08 voleva LinuxAudio.Plugins.CMT 26.08, che
        non c'era: il centro software lo mostrava, `aggiorna` diceva "nothing
        to do" (26 ott 2026). Quelle righe le ha solo il piano di `flatpak
        update`."""
        self.command("flatpak", r"""
            case $1 in
                remote-ls) printf 'app/com.brave.Browser/x86_64/stable\n'; exit 0 ;;
                --default-arch) printf 'x86_64\n'; exit 0 ;;
                update) ;;
                *) exit 1 ;;
            esac
            printf 'Looking for updates…\n\n\n'
            printf ' 1.\t   \tcom.brave.Browser\tstable\tu\tflathub\t< 120 MB\n'
            printf ' 2.\t   \torg.freedesktop.LinuxAudio.Plugins.CMT\t26.08\ti\tflathub\t< 54,3 kB\n'
            printf ' 3.\t   \torg.freedesktop.Platform.Debug\t26.08\ti\tflathub\t< 1 GB\n'
            printf '\nProceed with these changes to the system installation? [Y/n]: '
            IFS= read -r answer
            [[ $answer == n ]] || printf 'ANSWERED-%s\n' "$answer" >> "$TEST_ROOT/forbidden"
        """)
        output = self.bash("flatpak_refs update")
        self.assertEqual(
            output.splitlines(),
            ["app/com.brave.Browser/x86_64/stable",
             "runtime/org.freedesktop.LinuxAudio.Plugins.CMT/x86_64/26.08"])

    FLATPAK_TWO_REMOTES = r"""
        case $1 in
            list) printf 'system\tflathub\nsystem\tflathub\n'; exit 0 ;;
            remotes) printf 'fedora\tsystem,oci\nflathub\tsystem\n'; exit 0 ;;
            remote-ls) ;;
            *) exit 1 ;;
        esac
        printf '%s\n' "$*" >> "$TEST_ROOT/remote-ls-calls"
        remote=${!#}
        [[ $remote == fedora ]] && {
            printf 'error: Unable to load summary from remote fedora\n' >&2; exit 1; }
        n=$(grep -c . "$TEST_ROOT/remote-ls-calls")
        [[ -e $TEST_ROOT/flaky ]] && (( n == 1 )) && {
            printf 'error: Unable to load summary from remote flathub\n' >&2; exit 1; }
        [[ -e $TEST_ROOT/down ]] && {
            printf 'error: Unable to load summary from remote flathub\n' >&2; exit 1; }
        printf 'app/com.brave.Browser/x86_64/stable\napp/org.telegram.desktop/x86_64/stable\n'
    """

    def test_flatpak_update_list_survives_a_remote_that_does_not_answer(self):
        """Senza nome di remote, remote-ls abbandona l'intero elenco al primo
        remote che non risponde, e lo script diceva "nothing to do" (caso
        reale sul gemello Fedora, 7 nov 2026: cinque app saltate). Si
        interrogano solo i remote da cui e' installato qualcosa, uno per volta:
        `fedora`, che qui non fornisce niente, non viene nemmeno toccato."""
        self.command("flatpak", self.FLATPAK_TWO_REMOTES)
        output = self.bash("FP_RETRY_WAIT=0; flatpak_refs update")
        self.assertEqual(output.splitlines(),
                         ["app/com.brave.Browser/x86_64/stable",
                          "app/org.telegram.desktop/x86_64/stable"])
        self.assertEqual(
            (self.root / "remote-ls-calls").read_text().splitlines(),
            ["remote-ls --system --updates --all --columns=ref flathub"])

    def test_flatpak_update_list_retries_a_remote_once(self):
        """Un intoppo passeggero (rete appena salita) costa un secondo
        tentativo, non l'elenco."""
        self.command("flatpak", self.FLATPAK_TWO_REMOTES)
        (self.root / "flaky").touch()
        output = self.bash("FP_RETRY_WAIT=0; flatpak_refs update")
        self.assertEqual(output.splitlines(),
                         ["app/com.brave.Browser/x86_64/stable",
                          "app/org.telegram.desktop/x86_64/stable"])

    def test_flatpak_unreachable_remote_is_reported_not_silent(self):
        """Un remote che non risponde nemmeno al secondo tentativo non diventa
        "nothing to do": il passo Flatpak lo dice e non e' verde."""
        self.command("flatpak", self.FLATPAK_TWO_REMOTES)
        (self.root / "down").touch()
        output = self.bash("""
            FP_RETRY_WAIT=0
            mapfile -t got < <(flatpak_refs update)
            printf 'GOT=<%s>\\n' "${got[@]}"
            FU_UNREACH=(flathub)
            run_flatpak Test-update update 0 1000
            printf 'OK=%d FAIL=%d\\n' "$steps_ok" "$steps_fail"
        """)
        self.assertIn("GOT=<!flathub>", output)
        self.assertIn("not checked", output)
        self.assertIn("remote flathub did not answer", output)
        self.assertIn("OK=0 FAIL=1", output)

    def self_update_setup(self, published, installed="#!/bin/bash\necho vecchio\n"):
        """Finti curl (scarica `published`, o fallisce se None) e sudo (esegue
        il comando togliendo -n); lo script "installato" sta in TEST_ROOT."""
        (self.root / "installed").write_text(installed)
        if published is None:
            self.command("curl", 'echo "$*" >> "$TEST_ROOT/curl-calls"; exit 7')
        else:
            (self.root / "published").write_text(published)
            self.command("curl", r"""
                echo "$*" >> "$TEST_ROOT/curl-calls"
                while (( $# )); do [[ $1 == -o ]] && { cp "$TEST_ROOT/published" "$2"; exit 0; }; shift; done
                exit 2
            """)
        self.command("sudo", r"""
            [[ $1 == -n ]] && shift
            echo "$*" >> "$TEST_ROOT/sudo-calls"
            case $1 in
                chown|restorecon) exit 0 ;;                     # servirebbe root
                install) shift 5; exec install "$@" ;;          # via "-o root -g root"
            esac
            "$@"
        """)
        # Proprietario finto: i file del banco sono dell'utente che lo lancia.
        self.command("stat", 'echo "${FAKE_OWNER:-0}"')
        self.command("restorecon", "exit 97")
        return """
            SELF_PATH=$TEST_ROOT/installed
            SELF_RUNNING=$TEST_ROOT/installed
            self_update; printf 'RC=%d UPDATE=<%s> OK=%d FAIL=%d\\n' $? "$SCRIPT_UPDATE" "$steps_ok" "$steps_fail"
        """

    def test_self_update_installs_a_new_version_and_asks_to_relaunch(self):
        """Passo 0: una versione diversa su GitHub si installa subito e il
        chiamante deve rilanciarla, cosi' il giro lo fa la versione nuova (il
        7 nov 2026 la correzione dei Flatpak e' entrata solo a fine giro)."""
        body = self.self_update_setup("#!/bin/bash\necho nuovo\n")
        output = self.bash(body)
        self.assertIn("RC=10", output)
        self.assertEqual((self.root / "installed").read_text(), "#!/bin/bash\necho nuovo\n")
        self.assertTrue(os.access(self.root / "installed", os.X_OK))
        self.assertEqual(oct((self.root / "installed").stat().st_mode & 0o777), "0o755")

    def test_self_update_installs_as_root(self):
        """`sudo mv` lasciava lo script all'utente, riscrivibile senza password
        da qualunque suo programma (visto il 19 dic 2026)."""
        self.bash(self.self_update_setup("#!/bin/bash\necho nuovo\n"))
        calls = (self.root / "sudo-calls").read_text()
        self.assertRegex(calls, r"^install -o root -g root -m 755 \S+ \S+/installed\n$")
        self.assertEqual(list(self.root.glob("tmp.*")), [])

    def test_self_update_repairs_a_copy_owned_by_the_user(self):
        """Anche subito dopo il rilancio: la copia con la correzione l'ha messa
        li' la versione vecchia."""
        for relaunched in ("", "AGGIORNA_RELAUNCHED=$$\n"):
            with self.subTest(relaunched=relaunched):
                body = self.self_update_setup("#!/bin/bash\necho vecchio\n")
                (self.root / "sudo-calls").unlink(missing_ok=True)
                self.assertIn("RC=0", self.bash("export FAKE_OWNER=1000\n" + relaunched + body))
                calls = (self.root / "sudo-calls").read_text()
                self.assertIn(f"chown root:root {self.root}/installed", calls)
                self.assertIn(f"chmod 755 {self.root}/installed", calls)
                self.assertIn("restorecon", calls)

    def test_self_update_same_version_goes_on(self):
        body = self.self_update_setup("#!/bin/bash\necho vecchio\n")
        output = self.bash(body)
        self.assertIn("RC=0 UPDATE=<already up to date> OK=1 FAIL=0", output)
        self.assertFalse((self.root / "sudo-calls").exists())

    def test_self_update_never_installs_a_broken_download(self):
        """Un download troncato o che non e' uno script non sostituisce mai
        quello buono."""
        for broken in ("#!/bin/bash\nif true; then\n", "<html>404</html>\n", ""):
            with self.subTest(broken=broken):
                body = self.self_update_setup(broken)
                output = self.bash(body)
                self.assertIn("RC=0 UPDATE=<error ✗>", output)
                self.assertIn("FAIL=1", output)
                self.assertEqual((self.root / "installed").read_text(), "#!/bin/bash\necho vecchio\n")
                self.assertFalse((self.root / "sudo-calls").exists())

    def test_self_update_without_network_goes_on(self):
        body = self.self_update_setup(None)
        output = self.bash(body)
        self.assertIn("RC=0 UPDATE=<not checked> OK=1 FAIL=0", output)
        self.assertIn("GitHub unreachable", output)

    def test_self_update_after_relaunch_does_not_loop(self):
        """Dopo `exec` il PID e' lo stesso: la versione nuova si riconosce e
        non si riaggiorna. Un valore con un altro PID non conta."""
        body = self.self_update_setup("#!/bin/bash\necho ancora-piu-nuovo\n")
        output = self.bash("AGGIORNA_RELAUNCHED=$$\n" + body)
        self.assertIn("RC=0 UPDATE=<updated ✓> OK=1", output)
        self.assertFalse((self.root / "curl-calls").exists())
        output = self.bash("AGGIORNA_RELAUNCHED=1\n" + body)
        self.assertIn("RC=10", output)

    def test_self_update_leaves_a_local_copy_alone(self):
        """`./aggiorna` lanciato dal repo non viene sostituito a meta' prova."""
        body = self.self_update_setup("#!/bin/bash\necho nuovo\n").replace(
            "SELF_RUNNING=$TEST_ROOT/installed", "SELF_RUNNING=$TEST_ROOT/copia-locale")
        output = self.bash(body)
        self.assertIn("RC=0 UPDATE=<skipped (local copy)>", output)
        self.assertFalse((self.root / "curl-calls").exists())
        self.assertEqual((self.root / "installed").read_text(), "#!/bin/bash\necho vecchio\n")

    def test_relaunch_notice_counts_down_before_restarting(self):
        """Prima del rilancio l'utente legge perche' lo schermo ripartira', con
        un conto alla rovescia visibile (richiesta dell'utente, 7 nov 2026)."""
        start = time.monotonic()
        output = self.bash("RELAUNCH_WAIT=2; relaunch_notice")
        self.assertGreaterEqual(time.monotonic() - start, 1.9)
        self.assertIn("aggiorna was updated", output)
        self.assertIn("restarts by itself", output)
        self.assertLess(output.index("Restarting in \x1b[1m 2"), output.index("Restarting in \x1b[1m 1"))
        self.assertIn("Restarting now", output)
        self.assertEqual(SOURCE.count("\nRELAUNCH_WAIT=10\n"), 1)

    def inhibitors(self, busy_calls, mode="block", what="idle:sleep:shutdown"):
        """Finto busctl: per `busy_calls` chiamate c'e' anche il blocco di akmods,
        nel formato vero di `busctl call ... ListInhibitors` (systemd 262)."""
        self.command("busctl", f"""
            echo x >> "$TEST_ROOT/busctl-calls"
            others='"sleep" "UPower" "Pause device polling" "delay" 0 32220 "handle-power-key:handle-lid-switch" "PowerDevil" "KDE handles power events" "block" 1000 4919'
            if (( $(wc -l < "$TEST_ROOT/busctl-calls") <= {busy_calls} )); then
                echo "a(ssssuu) 3 $others \\"{what}\\" \\"akmods\\" \\"Akmods Transaction running\\" \\"{mode}\\" 0 101687"
            else
                echo "a(ssssuu) 2 $others"
            fi
        """)

    def test_reboot_waits_for_akmods_then_goes(self):
        """Riavviare mentre akmods compila veniva rifiutato da systemd (e prima
        della 257 interrompeva la compilazione): si aspetta, poi si riavvia."""
        self.inhibitors(2)
        output = self.terminal("do_reboot eval 'echo REBOOT-CMD $(wc -l < $TEST_ROOT/busctl-calls)'", [])
        self.assertIn("akmods: Akmods Transaction running", output)
        self.assertNotIn("PowerDevil", output)
        self.assertIn("REBOOT-CMD 3", output)
        self.assertLess(output.index("Waiting"), output.index("REBOOT-CMD"))

    def test_reboot_is_immediate_when_nothing_blocks(self):
        for mode, what in (("delay", "shutdown"), ("block", "sleep")):
            with self.subTest(mode=mode, what=what):
                self.inhibitors(99, mode, what)
                output = self.bash("do_reboot echo REBOOT-CMD")
                self.assertIn("REBOOT-CMD", output)
                self.assertNotIn("Waiting", output)

    def test_reboot_wait_can_be_given_up(self):
        self.inhibitors(9999)
        output = self.terminal("""
            RESET+=$'\\e[?25h'      # il segnale che il banco aspetta per rispondere
            do_reboot echo REBOOT-CMD && exit 9
            echo GIVEN-UP
        """, [("press q", "q")])
        self.assertIn("GIVEN-UP", output)
        self.assertNotIn("REBOOT-CMD", output)

    def test_reboot_refused_waits_again_or_reports(self):
        """Blocco nato fra il controllo e il comando: si riaspetta. Comando
        fallito senza blocchi: lo si dice, e lo script non esce come se nulla fosse."""
        self.command("busctl", """
            [ -f "$TEST_ROOT/busy" ] || exit 0
            rm "$TEST_ROOT/busy.2" 2>/dev/null || rm "$TEST_ROOT/busy"
            echo 'a(ssssuu) 1 "shutdown" "akmods" "Akmods Transaction running" "block" 0 1'
        """)
        output = self.bash("""
            try() { n=$((n+1)); echo "TRY $n"; (( n > 1 )) || { touch $TEST_ROOT/busy $TEST_ROOT/busy.2; return 1; }; }
            do_reboot try; echo "RC $?"
            do_reboot false; echo "RC $?"
        """)
        self.assertIn("TRY 2", output)
        self.assertIn("RC 0", output)
        self.assertIn("could not be started", output)
        self.assertIn("RC 1", output)

    def test_reboot_never_overrides_inhibitors(self):
        code = "\n".join(l for l in SOURCE.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r"reboot (-i|--force|-f)\b|check-inhibitors")
        main = code.split("detect_reboot_needed || true", 1)[1]
        self.assertNotRegex(main, r"(?m)^\s*sudo .*reboot")

    def test_main_flow_runs_self_update_before_planning(self):
        """Il passo 0 viene dopo password e keep-alive, prima del piano; in
        fondo non resta un secondo autoaggiornamento."""
        main = SOURCE.split("#== START", 1)[1]
        self.assertLess(main.index("sudo -v"), main.index("self_update"))
        self.assertLess(main.index("self_update"), main.index("plan_phase"))
        self.assertNotIn("githubusercontent", main)
        self.assertIn('exec "$SELF_PATH" "$@"', main)
        self.assertLess(main.index("relaunch_notice"), main.index('exec "$SELF_PATH"'))

    def test_flatpak_update_installs_refs_not_yet_there(self):
        """Un'estensione che manca non si puo' aggiornare: `flatpak update`
        la rifiuta perche' non e' installata, serve install. Se un ref
        precedente se l'e' portata dietro, resta un update che non fa niente."""
        self.command("flatpak", r"""
            state="$TEST_ROOT/installed"
            [[ -e $state ]] || printf 'app/com.obsproject.Studio/x86_64/stable\n' >"$state"
            if [[ $1 == info ]]; then grep -qxF "$2" "$state"; exit; fi
            printf '%s\n' "$1 ${!#}" >> "$TEST_ROOT/flatpak-ops"
            case $1 in
                update) grep -qxF "${!#}" "$state" || {
                            printf 'error: %s not installed\n' "${!#}" >&2; exit 1; } ;;
                install) printf '%s\n' "${!#}" >>"$state" ;;
                *) exit 1 ;;
            esac
            printf '100%%\n'
        """)
        self.bash("""
            run_flatpak Test-install update 0 1000 \
                app/com.obsproject.Studio/x86_64/stable \
                runtime/org.freedesktop.LinuxAudio.Plugins.CMT/x86_64/26.08
            (( steps_ok == 1 && steps_fail == 0 ))
        """)
        self.assertEqual(
            (self.root / "flatpak-ops").read_text().splitlines(),
            ["update app/com.obsproject.Studio/x86_64/stable",
             "install runtime/org.freedesktop.LinuxAudio.Plugins.CMT/x86_64/26.08"])

    def test_flatpak_unused_list_gives_full_refs(self):
        """`uninstall --unused` mostra id e branch separati: col solo id
        flatpak chiedeva quale fra le Locale 6.10, 6.11 e 5.15-25.08
        togliere e la rimozione abortiva (caso reale, 15 ott 2026)."""
        self.command("flatpak", r"""
            if [[ $1 == uninstall ]]; then
                printf '\n\n 1.\t   \torg.kde.Platform\t6.10\tr\n'
                printf ' 2.\t   \torg.kde.Platform.Locale\t6.10\tr\n'
                printf '\nProceed with these changes to the system installation? [Y/n]: '
                exit 0
            fi
            [[ $1 == list ]] || exit 1
            printf 'org.kde.Platform/x86_64/6.10\n'
            printf 'org.kde.Platform/x86_64/6.11\n'
            printf 'org.kde.Platform.Locale/x86_64/5.15-25.08\n'
            printf 'org.kde.Platform.Locale/x86_64/6.10\n'
            printf 'org.kde.Platform.Locale/x86_64/6.11\n'
        """)
        output = self.bash("flatpak_refs unused")
        self.assertEqual(
            output.splitlines(),
            ["runtime/org.kde.Platform/x86_64/6.10",
             "runtime/org.kde.Platform.Locale/x86_64/6.10"])

    def test_main_apt_calls_keep_command_argument_positions(self):
        prefix = ('sudo -n "${UNBUF[@]}" env LC_ALL=C '
                  'DEBIAN_FRONTEND=noninteractive apt-get -y -q '
                  '-o Dpkg::Use-Pty=0 ')
        calls = [l.strip() for l in SOURCE.splitlines() if l.strip().startswith(prefix)]
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].endswith("full-upgrade"), calls[0])
        self.assertTrue(calls[1].endswith("autoremove"), calls[1])
        # nessun sudo catturato senza -n: chiederebbe la password sotto la
        # pipeline, su /dev/tty, fuori dal log e sotto il disegno
        leftovers = [l.strip() for l in SOURCE.splitlines()
                     if "sudo env" in l and not l.lstrip().startswith("#")]
        self.assertEqual(leftovers, [])

    def test_self_update_curl_has_timeouts(self):
        """Nella zona muta dopo l'ultimo nodo non si muove piu' niente: un
        mirror che non risponde lascerebbe curl appeso senza spiegazioni."""
        line = next(l for l in SOURCE.splitlines() if "curl -fsSL" in l)
        self.assertIn("--connect-timeout", line)
        self.assertIn("--max-time", line)

if __name__ == "__main__":
    unittest.main()
