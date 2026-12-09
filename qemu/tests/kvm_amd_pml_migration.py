"""
Check AMD Page Modification Logging (PML) with a local live migration.
"""

import collections
import logging
import os
import re
import shlex

from avocado.utils import genio, process
from virttest import (
    cpu,
    data_dir,
    error_context,
    utils_kernel_module,
    utils_misc,
    utils_numeric,
    utils_package,
)

LOG = logging.getLogger("avocado.test")

# CPUID leaf 0x8000000A reports the SVM features in ECX, bit 4 is PML
PML_CPUID_LEAF = 0x8000000A
PML_CPUID_ECX_BIT = 4
# The test is restricted to AMD hosts in its cfg file
KVM_MODULE = "kvm_amd"
PML_PARAM = "pml"
HELPER_NAME = "pml_dirty"
GUEST_BUILD_PKGS = ["gcc"]
# Mount points of tracefs, the first one is the current default
TRACEFS_DIRS = ("/sys/kernel/tracing", "/sys/kernel/debug/tracing")
# KVM calls this function on every VM exit that finds logged pages in the PML
# buffer, so a call shows that the hardware logged writes. The test defines a
# kprobe event on it.
PML_FLUSH_FUNC = "kvm_flush_pml_buffer"
PML_FLUSH_PROBE = "kvm_pml_test/flush"
KVM_EXIT_EVENT = "kvm/kvm_exit"
COUNTED_EVENTS = (PML_FLUSH_PROBE, KVM_EXIT_EVENT)
# The events are counted per thread, to tell the VM under test from any other
# guest of the host. A vCPU thread id is what QMP reports as "thread-id".
HIST_KEY = "common_pid"

PmlConfig = collections.namedtuple(
    "PmlConfig", ["expect_pml", "size_mb", "rate_mb", "mig_speed", "dst_dir"]
)


def _get_host_pml_state():
    """
    Read the PML state reported by the host kvm module.

    :return: Whether PML is enabled, or None if the module has no PML
             parameter, which means the host kernel lacks AMD PML support.
    :rtype: bool or None
    """
    module_params = utils_misc.get_module_params("/sys", KVM_MODULE) or {}
    value = module_params.get(
        os.path.join("/sys/module", KVM_MODULE, "parameters", PML_PARAM)
    )
    return None if value is None else value in ("Y", "1")


def _check_pml_dmesg(params):
    """
    Look for the host kernel message that announces PML support.

    kvm_amd prints the message once, when the module loads, so it can be
    missing from the kernel log of a long running host. The sysfs parameter
    is the authoritative state, hence a missing message only logs a warning.

    :param params: Dictionary with the test parameters.
    """
    pattern = params.get("pml_dmesg_pattern", "Page modification logging supported")
    result = process.run("dmesg", ignore_status=True, verbose=False)
    if result.exit_status != 0:
        LOG.warning("Cannot read the host dmesg, skip the PML support message check")
    elif re.search(pattern, result.stdout_text, re.IGNORECASE):
        LOG.info("Found '%s' in the host dmesg", pattern)
    else:
        LOG.warning(
            "'%s' not found in the host dmesg, the kernel log may have wrapped",
            pattern,
        )


def _find_tracefs(test, params):
    """
    Find the host tracefs and check that it has the events used for counting.

    :param test: QEMU test object.
    :param params: Dictionary with the test parameters.
    :return: Mount point of tracefs.
    :rtype: str
    :raises TestCancel: If tracefs is not mounted or the host kernel lacks
                        the kvm_exit tracepoint, kprobe events or the
                        function that flushes the PML buffer.
    """
    configured = params.get("pml_tracefs_dir")
    candidates = (configured,) if configured else TRACEFS_DIRS
    for tracefs in candidates:
        if os.path.isdir(os.path.join(tracefs, "events")):
            break
    else:
        test.cancel("tracefs is not mounted, tried %s" % ", ".join(candidates))
    if not os.path.exists(os.path.join(tracefs, "events", KVM_EXIT_EVENT, "trigger")):
        test.cancel("The host kernel has no %s tracepoint" % KVM_EXIT_EVENT)
    for name in ("kprobe_events", "available_filter_functions"):
        if not os.path.exists(os.path.join(tracefs, name)):
            test.cancel("tracefs has no %s, cannot trace %s" % (name, PML_FLUSH_FUNC))
    # Lines look like "kvm_flush_pml_buffer" or "kvm_flush_pml_buffer [kvm]"
    if not genio.is_pattern_in_file(
        os.path.join(tracefs, "available_filter_functions"),
        r"^%s(\s|$)" % PML_FLUSH_FUNC,
    ):
        test.cancel("The host kernel has no %s function to trace" % PML_FLUSH_FUNC)
    return tracefs


def _verify_host(test, params, expect_pml):
    """
    Check that the host can run the variant under test.

    :param test: QEMU test object.
    :param params: Dictionary with the test parameters.
    :param expect_pml: Whether the variant expects PML to be enabled.
    :type expect_pml: bool
    :return: Mount point of the host tracefs.
    :rtype: str
    :raises TestCancel: If PML is not available on the host or the host
                        kernel lacks the tracepoints used for counting.
    """
    # The kernel parameter only exists when the kernel knows about PML, so
    # the CPU is checked first to tell an unsupported platform from an old
    # kernel. A missing leaf means the CPU has no PML.
    try:
        max_leaf = cpu.cpuid(0x80000000)[0]
        ecx = cpu.cpuid(PML_CPUID_LEAF)[2] if max_leaf >= PML_CPUID_LEAF else 0
    except cpu.UnsupportedCPU as err:
        test.cancel("Cannot read the CPU PML support: %s" % err)
    if not ((ecx >> PML_CPUID_ECX_BIT) & 1):
        test.cancel(
            "Platform has no AMD PML support, CPUID 0x%x ECX bit %d is 0"
            % (PML_CPUID_LEAF, PML_CPUID_ECX_BIT)
        )
    enabled = _get_host_pml_state()
    if enabled is None:
        test.cancel(
            "%s has no '%s' parameter, the host kernel lacks AMD PML support"
            % (KVM_MODULE, PML_PARAM)
        )
    if expect_pml and not enabled:
        test.cancel(
            "PML is not enabled in %s, the CPU may lack PML support" % KVM_MODULE
        )
    LOG.info("Host %s: %s=%s", KVM_MODULE, PML_PARAM, enabled)
    if expect_pml:
        _check_pml_dmesg(params)
    return _find_tracefs(test, params)


def _get_test_config(test, params):
    """
    Read the test parameters and reject the ones that cannot work.

    :param test: QEMU test object.
    :param params: Dictionary with the test parameters.
    :return: The variant expectation, the working set size in MiB, the dirty
             rate in MiB/s, the migration speed limit in bytes/s and the
             guest staging directory.
    :rtype: PmlConfig
    :raises TestError: If a parameter is missing or has an unusable value.
    """
    if params.get("expect_pml") is None:
        test.error("expect_pml must be set to yes or no by the variant")
    size_mb = (
        params.get_numeric("mem")
        * params.get_numeric("pml_dirty_mem_percent", 25)
        // 100
    )
    if size_mb < 1:
        test.error(
            "The guest working set is empty, check mem and pml_dirty_mem_percent"
        )
    rate_mb = params.get_numeric("pml_dirty_rate", 50)
    mig_speed = int(
        utils_numeric.normalize_data_size(params.get("mig_speed", "100M"), "B")
    )
    # A guest that dirties memory as fast as the migration copies it keeps
    # the precopy phase running until mig_timeout
    if not 0 < rate_mb * 1024 * 1024 < mig_speed:
        test.error(
            "pml_dirty_rate (%d MiB/s) must be positive and below mig_speed "
            "(%d bytes/s), or the migration never converges" % (rate_mb, mig_speed)
        )
    dst_dir = params.get("pml_dirty_dst_dir", "/var/tmp")
    if not os.path.isabs(dst_dir):
        test.error("pml_dirty_dst_dir must be an absolute path, got '%s'" % dst_dir)
    return PmlConfig(
        params.get_boolean("expect_pml"), size_mb, rate_mb, mig_speed, dst_dir
    )


def _install_dirty_helper(test, vm, session, dst_dir):
    """
    Copy the pml_dirty helper to the guest and build it.

    :param test: QEMU test object.
    :param vm: VM object.
    :param session: Guest session.
    :param dst_dir: Absolute guest directory to stage the helper in.
    :type dst_dir: str
    :return: Guest path of the helper binary.
    :rtype: str
    :raises TestCancel: If the build tools cannot be installed in the guest.
    """
    # install() skips the packages that are already installed
    if not utils_package.RemotePackageMgr(session, GUEST_BUILD_PKGS).install():
        test.cancel("Unable to install %s in the guest" % " ".join(GUEST_BUILD_PKGS))

    guest_dir = os.path.join(dst_dir, HELPER_NAME)
    session.cmd("rm -rf %s" % shlex.quote(guest_dir))
    vm.copy_files_to(data_dir.get_deps_dir(HELPER_NAME), dst_dir)
    session.cmd(
        "gcc -O2 -Wall -Wextra -o %s %s"
        % (
            shlex.quote(os.path.join(guest_dir, HELPER_NAME)),
            shlex.quote(os.path.join(guest_dir, HELPER_NAME + ".c")),
        )
    )
    return os.path.join(guest_dir, HELPER_NAME)


def _start_dirty_helper(test, session, helper, config, log_file, timeout):
    """
    Start the pml_dirty helper in the background and wait until it is ready.

    :param test: QEMU test object.
    :param session: Guest session.
    :param helper: Guest path of the helper binary.
    :param config: Test configuration, giving the working set size and rate.
    :type config: PmlConfig
    :param log_file: Guest file receiving the helper output.
    :param timeout: Seconds to wait for the helper to be ready.
    :raises TestError: If the helper does not become ready in time.
    """
    quoted_log = shlex.quote(log_file)
    session.cmd("rm -f %s" % quoted_log)
    session.cmd(
        "nohup %s -s %d -r %d > %s 2>&1 &"
        % (shlex.quote(helper), config.size_mb, config.rate_mb, quoted_log)
    )
    ready = utils_misc.wait_for(
        lambda: session.cmd_status("grep -q '^READY' %s" % quoted_log) == 0,
        timeout,
        first=1,
        step=1,
    )
    if not ready:
        test.error(
            "%s is not ready after %ss, output: %s"
            % (HELPER_NAME, timeout, session.cmd("cat %s" % quoted_log))
        )


def _stop_dirty_helper(test, session, log_file, timeout):
    """
    Stop the pml_dirty helper and check its verdict on the guest memory.

    :param test: QEMU test object.
    :param session: Guest session.
    :param log_file: Guest file receiving the helper output.
    :param timeout: Seconds to wait for the helper to exit.
    :raises TestError: If the helper gives no verdict.
    :raises TestFail: If the helper found a page that lost an update.
    """
    session.cmd("pkill -USR1 -x %s" % HELPER_NAME)
    if not utils_misc.wait_for(
        lambda: session.cmd_status("pgrep -x %s" % HELPER_NAME) != 0,
        timeout,
        first=1,
        step=1,
    ):
        test.error("%s did not exit after %ss" % (HELPER_NAME, timeout))
    output = session.cmd("cat %s" % shlex.quote(log_file))
    verdict = re.search(r"^RESULT (PASS|FAIL)\b.*$", output, re.M)
    if not verdict:
        test.error("%s gave no verdict, output: %s" % (HELPER_NAME, output))
    if verdict.group(1) != "PASS":
        test.fail("Guest memory lost updates during migration: %s" % output)
    LOG.info("Guest memory is consistent: %s", verdict.group(0).strip())


def _kprobe_event(tracefs, action):
    """
    Write a command to the kprobe_events file of tracefs.

    :param tracefs: Mount point of tracefs.
    :type tracefs: str
    :param action: Command, such as "p:group/name function" to define an event
        or "-:group/name" to delete it.
    :type action: str
    :raises OSError: If the kernel rejects the command.
    """
    # Append without seeking: opening the file for truncation deletes every
    # kprobe event of the host, and a seek to the end is rejected by tracefs.
    fd = os.open(os.path.join(tracefs, "kprobe_events"), os.O_WRONLY | os.O_APPEND)
    try:
        os.write(fd, (action + "\n").encode())
    finally:
        os.close(fd)


def _start_pml_exit_counters(tracefs):
    """
    Attach histogram triggers that count the PML flushes and KVM exit events.

    The kernel counts the events itself, so nothing is recorded per exit and
    the host load stays flat even while a guest takes many nested page
    faults. A trigger or kprobe event with the same name, left by an earlier
    run, is removed first because the kernel refuses to add a duplicate.

    :param tracefs: Mount point of tracefs.
    :type tracefs: str
    """
    for event in COUNTED_EVENTS:
        try:
            # genio.append_one_line() seeks before writing, which tracefs
            # rejects, so each trigger command is one plain write.
            genio.write_one_line(
                os.path.join(tracefs, "events", event, "trigger"),
                "!hist:keys=%s" % HIST_KEY,
            )
        except OSError:
            # Nothing to remove, which is the normal case
            pass
    try:
        _kprobe_event(tracefs, "-:%s" % PML_FLUSH_PROBE)
    except OSError:
        pass
    _kprobe_event(tracefs, "p:%s %s" % (PML_FLUSH_PROBE, PML_FLUSH_FUNC))
    for event in COUNTED_EVENTS:
        genio.write_one_line(
            os.path.join(tracefs, "events", event, "trigger"),
            "hist:keys=%s" % HIST_KEY,
        )


def _read_hist_counts(tracefs, event):
    """
    Read the hit count of each thread from a histogram trigger.

    :param tracefs: Mount point of tracefs.
    :type tracefs: str
    :param event: Event path under the events directory.
    :type event: str
    :return: Hit count per thread id.
    :rtype: dict
    """
    pattern = re.compile(r"\{\s*%s:\s*(\d+)\s*\}\s*hitcount:\s*(\d+)" % HIST_KEY)
    counts = {}
    for line in genio.read_all_lines(os.path.join(tracefs, "events", event, "hist")):
        match = pattern.search(line)
        if match:
            counts[int(match.group(1))] = int(match.group(2))
    return counts


def _stop_pml_exit_counters(tracefs):
    """
    Remove the histogram triggers and the kprobe event, also on error paths.

    :param tracefs: Mount point of tracefs.
    :type tracefs: str
    """
    for event in COUNTED_EVENTS:
        try:
            genio.write_one_line(
                os.path.join(tracefs, "events", event, "trigger"),
                "!hist:keys=%s" % HIST_KEY,
            )
        except OSError as err:
            LOG.warning("Cannot remove the histogram on %s: %s", event, err)
    # Only after the histogram is gone, the kernel refuses to delete a busy event
    try:
        _kprobe_event(tracefs, "-:%s" % PML_FLUSH_PROBE)
    except OSError as err:
        LOG.warning("Cannot remove the kprobe event %s: %s", PML_FLUSH_PROBE, err)


def _migrate_and_count_pml_exits(vm, params, env, config, tracefs):
    """
    Run a local live migration and count the exits it caused on the host.

    Only the events of the vCPU threads of the migrated VM count. Other guests
    of the host would otherwise make the PML flush count meaningless.

    :param vm: VM object, switched to the destination VM on return.
    :param params: Dictionary with the test parameters.
    :param env: Dictionary with test environment.
    :param config: Test configuration, giving the migration speed limit.
    :type config: PmlConfig
    :param tracefs: Mount point of tracefs.
    :type tracefs: str
    :return: Number of kvm_flush_pml_buffer calls and number of KVM exits of
        any reason, both on the vCPU threads of the source VM.
    :rtype: tuple of int
    """
    # The threads of the source VM, read before vm switches to the destination
    vcpu_pids = set(vm.get_vcpu_pids())
    try:
        _start_pml_exit_counters(tracefs)
        vm.migrate(
            params.get_numeric("mig_timeout", 1800),
            params.get("migration_protocol", "tcp"),
            env=env,
            migrate_parameters=({"max-bandwidth": config.mig_speed}, None),
        )
        flush_counts = _read_hist_counts(tracefs, PML_FLUSH_PROBE)
        exit_counts = _read_hist_counts(tracefs, KVM_EXIT_EVENT)
    finally:
        _stop_pml_exit_counters(tracefs)
    pml_flushes = sum(c for pid, c in flush_counts.items() if pid in vcpu_pids)
    kvm_exits = sum(count for pid, count in exit_counts.items() if pid in vcpu_pids)
    LOG.info(
        "Counted %d %s calls and %d KVM exits on the vCPU threads %s "
        "(host wide: %d and %d)",
        pml_flushes,
        PML_FLUSH_FUNC,
        kvm_exits,
        sorted(vcpu_pids),
        sum(flush_counts.values()),
        sum(exit_counts.values()),
    )
    return pml_flushes, kvm_exits


def _check_pml_flushes(test, expect_pml, pml_flushes, kvm_exits):
    """
    Check the PML flush count against the variant under test.

    A zero KVM exit count means the host counters captured nothing, so the
    zero PML flush count is not evidence that PML is idle. Report that as an
    error, not as a failure of the PML check.

    :param test: QEMU test object.
    :param expect_pml: Whether the variant expects PML to be enabled.
    :type expect_pml: bool
    :param pml_flushes: Number of kvm_flush_pml_buffer calls seen during the
        migration.
    :type pml_flushes: int
    :param kvm_exits: Number of KVM exits of any reason seen during the
        migration, used as a control that the counters work.
    :type kvm_exits: int
    :raises TestError: If the counters saw no KVM exits at all.
    :raises TestFail: If the PML flush count does not match the PML state.
    """
    if not kvm_exits:
        test.error(
            "The host counted no KVM exits on the vCPU threads of the VM during "
            "the migration, so the counters are not working and the %s "
            "count is not valid" % PML_FLUSH_FUNC
        )
    if expect_pml and not pml_flushes:
        test.fail(
            "PML is enabled but %s was never called during the migration, "
            "so the hardware logged no write" % PML_FLUSH_FUNC
        )
    if not expect_pml and pml_flushes:
        test.fail(
            "PML is disabled but %s was called %d times" % (PML_FLUSH_FUNC, pml_flushes)
        )
    LOG.info("Saw %d %s calls, expect_pml=%s", pml_flushes, PML_FLUSH_FUNC, expect_pml)


@error_context.context_aware
def run(test, params, env):
    """
    Check AMD PML while a busy guest is live migrated on the same host.

    1) Check that the CPU has PML (CPUID), that the host PML state matches
       the variant: on (the kvm_amd default, with the "Page modification
       logging supported" kernel message) or off (kvm_amd reloaded with
       pml=0 by this test after the checks, and restored at the end), and
       that the host kernel has the tracepoints used for counting.
    2) Log in to the guest and build the pml_dirty helper.
    3) Start the helper, which keeps dirtying a working set in the guest.
    4) Count the kvm_flush_pml_buffer calls and the KVM exits of the vCPU
       threads of the VM on the host, with in-kernel histograms, while the
       guest is live migrated to a local destination with a capped speed.
    5) Log in to the destination guest and check the helper survived.
    6) Stop the helper and check that every page holds the expected epoch,
       i.e. the migration lost no dirty page.
    7) Check that the PML buffer was flushed with PML on and never with PML
       off.

    :param test: QEMU test object.
    :param params: Dictionary with the test parameters.
    :param env: Dictionary with test environment.
    """
    config = _get_test_config(test, params)
    login_timeout = params.get_numeric("login_timeout", 360)
    helper_timeout = params.get_numeric("pml_dirty_timeout", 120)
    log_file = os.path.join(config.dst_dir, "pml_dirty.log")

    vm = env.get_vm(params["main_vm"])
    session = None
    kvm_handler = None
    try:
        error_context.context("Check the host PML state", LOG.info)
        tracefs = _verify_host(test, params, config.expect_pml)
        if not config.expect_pml:
            error_context.context("Reload kvm_amd with PML disabled", LOG.info)
            kvm_handler = utils_kernel_module.KernelModuleHandler(KVM_MODULE)
            kvm_handler.reload_module(False, "%s=0" % PML_PARAM)
            if _get_host_pml_state() is not False:
                test.error(
                    "PML is still enabled in %s after reloading it with pml=0"
                    % KVM_MODULE
                )
        vm.create()
        vm.verify_alive()

        error_context.context("Prepare the dirty helper in the guest", LOG.info)
        session = vm.wait_for_login(timeout=login_timeout)
        helper = _install_dirty_helper(test, vm, session, config.dst_dir)
        _start_dirty_helper(test, session, helper, config, log_file, helper_timeout)
        session.close()
        session = None

        error_context.context("Live migrate the guest locally", LOG.info)
        pml_flushes, kvm_exits = _migrate_and_count_pml_exits(
            vm, params, env, config, tracefs
        )

        error_context.context("Check the guest memory after migration", LOG.info)
        session = vm.wait_for_login(timeout=login_timeout)
        if session.cmd_status("pgrep -x %s" % HELPER_NAME) != 0:
            test.fail(
                "%s did not survive the migration, output: %s"
                % (HELPER_NAME, session.cmd("cat %s" % shlex.quote(log_file)))
            )
        _stop_dirty_helper(test, session, log_file, helper_timeout)

        error_context.context("Check the PML buffer flushes", LOG.info)
        _check_pml_flushes(test, config.expect_pml, pml_flushes, kvm_exits)
    finally:
        try:
            if session is not None:
                session.close()
            vm.destroy(gracefully=False)
        finally:
            if kvm_handler is not None:
                kvm_handler.restore()
