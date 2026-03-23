"""
EVPN Fabric Deployer - Wait and Retry Utilities

Provides blocking helpers that poll remote services until they become
reachable or until a hard timeout fires.  All functions emit structured
log messages so callers get progress visibility without custom print
statements.

Functions
---------
    wait_for_ssh(host, port, timeout, interval)
        Block until a TCP connection to the given SSH endpoint succeeds.

    wait_for_https(host, port, timeout, interval)
        Block until an HTTPS GET to the given host returns any HTTP response.

    wait_for_nodes_booted(cml_client, lab, node_names, timeout, interval)
        Block until all named CML nodes report BOOTED state.

    retry(func, max_retries, delay, exceptions)
        Call ``func`` up to ``max_retries`` times, sleeping ``delay`` seconds
        between attempts, re-raising the last exception on exhaustion.
"""

from __future__ import annotations

import logging
import socket
import ssl
import time
import urllib.request
import urllib.error
from typing import Any, Callable, Optional, Sequence, Tuple, Type, Union

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------

ExceptionTypes = Union[Type[Exception], Tuple[Type[Exception], ...]]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _elapsed_label(start: float) -> str:
    """Return a human-readable elapsed-time string, e.g. '42s' or '3m 07s'."""
    seconds = int(time.monotonic() - start)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60:02d}s"


def _deadline(timeout: int) -> float:
    """Return the absolute monotonic clock value for the given timeout (seconds)."""
    return time.monotonic() + timeout


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def wait_for_ssh(
    host: str,
    port: int = 22,
    timeout: int = 600,
    interval: int = 10,
) -> bool:
    """
    Block until a TCP connection to ``host:port`` succeeds or the timeout fires.

    Uses a raw socket connect so it works even before SSH's banner is ready.
    The connect attempt itself is capped at ``interval`` seconds so a stalled
    TCP handshake never causes an over-long wait.

    Parameters
    ----------
    host:
        Hostname or IP address to probe.
    port:
        TCP port to connect to.  Defaults to 22 (SSH).
    timeout:
        Maximum number of seconds to wait overall.  Defaults to 600.
    interval:
        Seconds to sleep between unsuccessful attempts.  Defaults to 10.

    Returns
    -------
    bool
        ``True`` when the port becomes reachable within the timeout window.

    Raises
    ------
    TimeoutError
        If the host is still unreachable after ``timeout`` seconds.
    """
    deadline = _deadline(timeout)
    start = time.monotonic()
    attempt = 0

    logger.info(
        "Waiting for SSH on %s:%d  (timeout=%ds, interval=%ds)",
        host, port, timeout, interval,
    )

    while time.monotonic() < deadline:
        attempt += 1
        try:
            with socket.create_connection((host, port), timeout=min(interval, 10)):
                elapsed = _elapsed_label(start)
                logger.info(
                    "SSH reachable on %s:%d after %s (%d attempt(s)).",
                    host, port, elapsed, attempt,
                )
                return True
        except OSError as exc:
            remaining = int(deadline - time.monotonic())
            logger.debug(
                "SSH not yet available on %s:%d – attempt %d failed (%s). "
                "Retrying in %ds (%ds remaining).",
                host, port, attempt, exc, interval, max(remaining, 0),
            )

        # Sleep only if we still have budget
        sleep_secs = min(interval, max(0, int(deadline - time.monotonic())))
        if sleep_secs > 0:
            time.sleep(sleep_secs)

    raise TimeoutError(
        f"SSH on {host}:{port} did not become reachable within {timeout}s "
        f"({attempt} attempt(s) made)."
    )


def wait_for_https(
    host: str,
    port: int = 443,
    timeout: int = 300,
    interval: int = 10,
    verify_tls: bool = False,
    path: str = "/",
) -> bool:
    """
    Block until an HTTPS GET to ``host:port`` returns any HTTP response.

    A response is considered success regardless of HTTP status code (the
    service is "up" if it replies at all).  TLS certificate verification
    is disabled by default because lab environments use self-signed certs.

    Parameters
    ----------
    host:
        Hostname or IP address to probe.
    port:
        HTTPS port.  Defaults to 443.
    timeout:
        Maximum number of seconds to wait overall.  Defaults to 300.
    interval:
        Seconds to sleep between unsuccessful attempts.  Defaults to 10.
    verify_tls:
        Whether to enforce TLS certificate validation.  Defaults to ``False``
        to accommodate self-signed certificates in lab/staging environments.
    path:
        URL path to request.  Defaults to ``'/'``.

    Returns
    -------
    bool
        ``True`` when the HTTPS endpoint responds within the timeout window.

    Raises
    ------
    TimeoutError
        If the endpoint is still unreachable after ``timeout`` seconds.
    """
    url = f"https://{host}:{port}{path}"
    deadline = _deadline(timeout)
    start = time.monotonic()
    attempt = 0

    # Build an SSL context appropriate for the verify_tls setting
    ssl_ctx = ssl.create_default_context()
    if not verify_tls:
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

    logger.info(
        "Waiting for HTTPS on %s  (timeout=%ds, interval=%ds, tls_verify=%s)",
        url, timeout, interval, verify_tls,
    )

    while time.monotonic() < deadline:
        attempt += 1
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(
                req,
                timeout=min(interval, 15),
                context=ssl_ctx,
            ) as resp:
                status = resp.status
            elapsed = _elapsed_label(start)
            logger.info(
                "HTTPS endpoint %s responded (HTTP %d) after %s (%d attempt(s)).",
                url, status, elapsed, attempt,
            )
            return True

        except urllib.error.HTTPError as http_err:
            # Any HTTP response means the service is up (even 4xx/5xx)
            elapsed = _elapsed_label(start)
            logger.info(
                "HTTPS endpoint %s responded (HTTP %d) after %s (%d attempt(s)).",
                url, http_err.code, elapsed, attempt,
            )
            return True

        except Exception as exc:  # noqa: BLE001
            remaining = int(deadline - time.monotonic())
            logger.debug(
                "HTTPS not yet available at %s – attempt %d failed (%s: %s). "
                "Retrying in %ds (%ds remaining).",
                url, attempt, type(exc).__name__, exc, interval, max(remaining, 0),
            )

        sleep_secs = min(interval, max(0, int(deadline - time.monotonic())))
        if sleep_secs > 0:
            time.sleep(sleep_secs)

    raise TimeoutError(
        f"HTTPS endpoint {url} did not become reachable within {timeout}s "
        f"({attempt} attempt(s) made)."
    )


def wait_for_nodes_booted(
    cml_client: Any,
    lab: Any,
    node_names: Sequence[str],
    timeout: int = 900,
    interval: int = 30,
) -> bool:
    """
    Block until every named node in a CML lab reports the ``BOOTED`` state.

    Designed to work with the ``virl2_client`` (CML Python SDK) objects but
    intentionally typed as ``Any`` to avoid a hard import dependency.  The
    function expects:

    * ``lab.get_node_by_label(name)`` - returns a node object
    * ``node.state`` - property returning a string state, e.g. ``'BOOTED'``

    Parameters
    ----------
    cml_client:
        An authenticated CML API client instance (used for context in log
        messages; not called directly here).
    lab:
        A CML ``Lab`` object that owns the nodes.
    node_names:
        Ordered collection of node label strings to wait for.
    timeout:
        Maximum total wait time in seconds.  Defaults to 900 (15 minutes).
    interval:
        Seconds between state-poll cycles.  Defaults to 30.

    Returns
    -------
    bool
        ``True`` when all nodes have reached ``BOOTED``.

    Raises
    ------
    TimeoutError
        If one or more nodes have not reached ``BOOTED`` within ``timeout``
        seconds.
    ValueError
        If ``node_names`` is empty.
    """
    if not node_names:
        raise ValueError("node_names must contain at least one node label.")

    deadline = _deadline(timeout)
    start = time.monotonic()
    target_state = "BOOTED"
    booted: set = set()
    pending = list(node_names)

    logger.info(
        "Waiting for %d CML node(s) to reach %s: %s  (timeout=%ds, interval=%ds)",
        len(node_names), target_state, list(node_names), timeout, interval,
    )

    while time.monotonic() < deadline:
        still_pending = []

        for name in pending:
            try:
                node = lab.get_node_by_label(name)
                state = node.state
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Could not retrieve state for node '%s': %s – will retry.", name, exc
                )
                still_pending.append(name)
                continue

            if state == target_state:
                booted.add(name)
                logger.info(
                    "Node '%s' is %s  (%d/%d done, elapsed %s).",
                    name, target_state, len(booted), len(node_names),
                    _elapsed_label(start),
                )
            else:
                logger.debug(
                    "Node '%s' is in state '%s', waiting for %s.",
                    name, state, target_state,
                )
                still_pending.append(name)

        pending = still_pending

        if not pending:
            elapsed = _elapsed_label(start)
            logger.info(
                "All %d node(s) reached %s in %s.",
                len(node_names), target_state, elapsed,
            )
            return True

        remaining = int(deadline - time.monotonic())
        logger.info(
            "%d/%d node(s) still pending (%s). Next poll in %ds (%ds remaining).",
            len(pending), len(node_names), pending, interval, max(remaining, 0),
        )

        sleep_secs = min(interval, max(0, int(deadline - time.monotonic())))
        if sleep_secs > 0:
            time.sleep(sleep_secs)

    not_booted = [n for n in node_names if n not in booted]
    raise TimeoutError(
        f"{len(not_booted)} CML node(s) did not reach {target_state} within "
        f"{timeout}s.  Still pending: {not_booted}"
    )


def retry(
    func: Callable[..., Any],
    max_retries: int = 3,
    delay: int = 10,
    exceptions: ExceptionTypes = (Exception,),
    *args: Any,
    **kwargs: Any,
) -> Any:
    """
    Call ``func(*args, **kwargs)`` up to ``max_retries`` times.

    Sleeps ``delay`` seconds between consecutive failed attempts.  If every
    attempt raises an exception from ``exceptions``, the final exception is
    re-raised to the caller.

    This utility can be used both as a plain function call and as the basis
    for a decorator (see example below).

    Parameters
    ----------
    func:
        The callable to execute.
    max_retries:
        Maximum number of attempts.  Must be >= 1.  Defaults to 3.
    delay:
        Seconds to sleep between attempts.  Defaults to 10.
    exceptions:
        Exception type or tuple of exception types to catch and retry.
        Any other exception propagates immediately.  Defaults to
        ``(Exception,)``.
    *args:
        Positional arguments forwarded to ``func``.
    **kwargs:
        Keyword arguments forwarded to ``func``.

    Returns
    -------
    Any
        The return value of the first successful ``func`` call.

    Raises
    ------
    ValueError
        If ``max_retries < 1``.
    Exception
        The last caught exception if all attempts are exhausted.

    Examples
    --------
    Plain call::

        result = retry(requests.get, max_retries=5, delay=5,
                       exceptions=(requests.ConnectionError,),
                       "https://api.example.com/health")

    As a decorator factory::

        import functools

        def retryable(max_retries=3, delay=10, exceptions=(Exception,)):
            def decorator(func):
                @functools.wraps(func)
                def wrapper(*args, **kwargs):
                    return retry(func, max_retries, delay, exceptions, *args, **kwargs)
                return wrapper
            return decorator

        @retryable(max_retries=4, delay=5)
        def fetch_data(url):
            ...
    """
    if max_retries < 1:
        raise ValueError(f"max_retries must be >= 1, got {max_retries}.")

    last_exc: Optional[Exception] = None

    for attempt in range(1, max_retries + 1):
        try:
            result = func(*args, **kwargs)
            if attempt > 1:
                logger.info(
                    "retry: '%s' succeeded on attempt %d/%d.",
                    getattr(func, "__name__", repr(func)),
                    attempt,
                    max_retries,
                )
            return result

        except exceptions as exc:  # type: ignore[misc]
            last_exc = exc
            func_name = getattr(func, "__name__", repr(func))

            if attempt < max_retries:
                logger.warning(
                    "retry: '%s' failed on attempt %d/%d (%s: %s). "
                    "Retrying in %ds.",
                    func_name,
                    attempt,
                    max_retries,
                    type(exc).__name__,
                    exc,
                    delay,
                )
                time.sleep(delay)
            else:
                logger.error(
                    "retry: '%s' failed on all %d attempt(s). "
                    "Last error: %s: %s",
                    func_name,
                    max_retries,
                    type(exc).__name__,
                    exc,
                )

    # All attempts exhausted – re-raise the last exception
    raise last_exc  # type: ignore[misc]
