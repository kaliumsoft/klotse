import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid

from ..k8s.process_env import environment, proxy_variables
from ..plugins.api import ENV_NAME


NODE_SHELL_IMAGE = "docker.io/library/alpine"


def kubectl_base(context, kubeconfig=None):
    """kubectl with an explicit context, and an explicit --kubeconfig when a custom one is selected."""
    return ["kubectl"] + (["--kubeconfig", kubeconfig] if kubeconfig else []) + ["--context", context]


def kubectl_args(action, context, namespace, pod, container=None, kubeconfig=None):
    """argv for an interactive kubectl session. action: 'shell' (exec) or 'attach'."""
    base = kubectl_base(context, kubeconfig) + ["-n", namespace]
    if action == "shell":
        cmd = base + ["exec", "-it", pod] + (["-c", container] if container else []) + ["--", "sh"]
    elif action == "attach":
        cmd = base + ["attach", "-it", pod] + (["-c", container] if container else [])
    else:
        raise ValueError(f"Unknown action {action}")
    return cmd


DEBUG_IMAGE = "docker.io/library/busybox"


def debug_args(context, namespace, pod, image, target=None, name=None, kubeconfig=None):
    """argv for `kubectl debug`: an interactive ephemeral container with `image` in the pod, sharing the process namespace of
    `target` (a container of the pod) when one is named. Ephemeral containers cannot be removed from a pod afterwards."""
    cmd = kubectl_base(context, kubeconfig) + ["-n", namespace, "debug", "-it", pod, f"--image={image}"]
    if target:
        cmd.append(f"--target={target}")
    if name:
        cmd.append(f"--container={name}")
    return cmd + ["--", "sh"]


def node_shell_args(context, node, namespace="default", image=NODE_SHELL_IMAGE, kubeconfig=None):
    """Linux defaults from the installed kubectl-node-shell v1.11.0 script.

    Use kubectl's attached run/--rm lifecycle so this works on all local
    platforms without installing the shell plugin or requiring a local shell.
    """
    pod = f"nsenter-{uuid.uuid4().hex[:12]}"
    overrides = {"spec": {
        "nodeName": node,
        "hostPID": True,
        "hostIPC": True,
        "hostNetwork": True,
        "imagePullSecrets": None,
        "containers": [{
            "name": "nsenter", "image": image,
            "securityContext": {"privileged": True},
            "stdin": True, "stdinOnce": True, "tty": True,
            "command": ["nsenter", "--target", "1", "--mount", "--uts", "--ipc",
                        "--net", "--pid", "bash", "-l"],
            "resources": {}, "volumeMounts": [],
        }],
        "tolerations": [
            {"key": "CriticalAddonsOnly", "operator": "Exists"},
            {"effect": "NoExecute", "operator": "Exists"},
        ],
        "volumes": [],
    }}
    return kubectl_base(context, kubeconfig) + ["--namespace", namespace,
            "run", pod, "--image", image, "--restart=Never", "--rm", "-it",
            "--pod-running-timeout=1m", "--overrides", json.dumps(overrides)]


def _mac_session_command(argv, mac_terminal):
    if getattr(sys, "frozen", False):
        # Packaged app: there is no separate Python or script file, so the app binary itself runs the session.
        return "exec " + shlex.join([sys.executable, "--terminal-session", mac_terminal, json.dumps(argv)])
    # Replace the login shell; the standalone runner closes only its own session.
    runner = str(Path(__file__).with_name("terminal_session.py").resolve())
    return "exec " + shlex.join([sys.executable, runner, mac_terminal, json.dumps(argv)])


def _external_session_script(argv, variables=None):
    """Create a unique self-cleaning shell script for a local terminal session."""
    fd, path = tempfile.mkstemp(prefix="klotse-terminal-", suffix=".sh")
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as script:
            script.write("#!/bin/sh\n")
            script.write("trap 'rm -f -- \"$0\"' EXIT\n")
            script.write(_export_lines(variables))
            script.write(f"{shlex.join(argv)}; status=$?\n")
            script.write("printf '\\nSession ended. Press Enter to close.'\n")
            script.write("read -r answer\n")
            script.write("exit \"$status\"\n")
        return path
    except Exception:
        try:
            Path(path).unlink()
        except OSError:
            pass
        raise


def _windows_session_file(argv):
    """Keep command arguments as data: cmd.exe must never interpret them."""
    fd, path = tempfile.mkstemp(prefix="klotse-terminal-", suffix=".json")
    try:
        with open(fd, "w", encoding="utf-8") as command:
            json.dump(argv, command)
        return path
    except Exception:
        try:
            Path(path).unlink()
        except OSError:
            pass
        raise


def _export_lines(variables):
    """Shell lines that export the plugins' variables for a cluster (see k8s/process_env) inside a private session script:
    never on a command line, where other users of the computer could read them in the process list."""
    return "".join(f"export {name}={shlex.quote(value)}\n" for name, value in (variables or {}).items()
                   if ENV_NAME.fullmatch(name))


def _mac_session_script(argv, mac_terminal, variables=None):
    """Create a unique script; AppleScript passes only the new window/session target to it."""
    fd, path = tempfile.mkstemp(prefix="klotse-terminal-", suffix=".sh")
    runner = str(Path(__file__).with_name("terminal_session.py").resolve())
    if getattr(sys, "frozen", False):
        runner_args = [sys.executable, "--terminal-session", mac_terminal, json.dumps(argv)]
    else:
        runner_args = [sys.executable, runner, mac_terminal, json.dumps(argv)]
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as script:
            script.write("#!/bin/sh\n")
            script.write(_export_lines(variables))
            script.write(f"{shlex.join(runner_args)} \"$@\"; status=$?\n")
            script.write("rm -f -- \"$0\"\nexit \"$status\"\n")
        return path
    except Exception:
        try:
            Path(path).unlink()
        except OSError:
            pass
        raise


def _with_proxy(argv):
    """A POSIX terminal starts its own shell, which does not inherit this process's environment, so the app's proxy goes in
    front of the command as `env NAME=value`. Windows passes the environment to the console process instead."""
    variables = proxy_variables()
    if not variables or sys.platform == "win32":
        return argv
    return ["env", *[f"{key}={value}" for key, value in variables.items()], *argv]


def open_terminal(argv, mac_terminal="Terminal", variables=None):
    """Open an interactive session; macOS sessions close after a successful command. `variables` are what the plugins add
    for the cluster: the environment of the console process on Windows, exported in the private session script elsewhere."""
    argv = _with_proxy(argv)
    if sys.platform == "win32":
        path = _windows_session_file(argv)
        if getattr(sys, "frozen", False):
            runner = [sys.executable, "--terminal-session", "Windows", path]
        else:
            executable = Path(sys.executable)
            if executable.name.lower() == "pythonw.exe":
                executable = executable.with_name("python.exe")
            runner = [str(executable), str(Path(__file__).with_name("terminal_session.py").resolve()), "Windows", path]
        try:
            # A pythonw/frozen parent may have invalid standard handles. The runner opens its own new console streams.
            subprocess.Popen(runner, creationflags=subprocess.CREATE_NEW_CONSOLE, env=environment(variables),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            Path(path).unlink(missing_ok=True)
            raise
    elif sys.platform == "darwin":
        # Pass the shell command as an AppleScript argument, never as script source.
        if mac_terminal == "Terminal":
            command = _mac_session_command(argv, mac_terminal)
            script = ('on run argv\n tell application "Terminal"\n activate\n'
                      ' set shellTab to do script ""\n'
                      ' set shellWindowID to id of front window\n'
                      ' set targetTTY to tty of shellTab\n'
                      ' do script ((item 1 of argv) & " " & quoted form of (shellWindowID as text)'
                      ' & " " & quoted form of targetTTY) in shellTab\n end tell\nend run')
        elif mac_terminal == "iTerm2":
            command = _mac_session_command(argv, mac_terminal)
            script = ('on run argv\n tell application "iTerm2"\n activate\n'
                      ' set shellWindow to (create window with default profile)\n'
                      ' set shellWindowID to id of shellWindow\n'
                      ' tell current session of shellWindow\n'
                      ' set sessionID to unique ID\n'
                      ' write text ((item 1 of argv) & " " & quoted form of (shellWindowID as text)'
                      ' & " " & quoted form of sessionID)\n'
                      ' end tell\n end tell\nend run')
        else:
            raise ValueError(f"Unsupported macOS terminal: {mac_terminal}")
        script_path = _mac_session_script(argv, mac_terminal, variables)
        command = "exec " + shlex.join(["/bin/sh", script_path])
        try:
            subprocess.run(["osascript", "-e", script, command], check=True,
                           capture_output=True, text=True, timeout=15)
        except subprocess.CalledProcessError as error:
            Path(script_path).unlink(missing_ok=True)
            raise RuntimeError(f"Could not open {mac_terminal}: {error.stderr or error}") from error
        except subprocess.TimeoutExpired as error:
            Path(script_path).unlink(missing_ok=True)  # it may hold exported credentials
            raise RuntimeError(f"Could not open {mac_terminal}: it did not answer within {error.timeout} seconds") from None
    else:
        for terminal, args in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
                               ("konsole", ["-e"]), ("xterm", ["-e"])):
            executable = shutil.which(terminal)
            if executable:
                script = _external_session_script(argv, variables)
                try:
                    subprocess.Popen([executable, *args, "/bin/sh", script])
                except Exception:
                    try:
                        Path(script).unlink()
                    except OSError:
                        pass
                    raise
                return
        raise RuntimeError("No supported terminal found (x-terminal-emulator, gnome-terminal, konsole or xterm)")
