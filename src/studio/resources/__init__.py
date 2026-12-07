"""GPU and memory resources (ADR-0007, design m0.4 section 6): probes, admission, the GPU state machine, the
ComfyUI hand-off, the lease, return conditions and the sleep guard.

Library code only; the supervisor loop that drives it lives in the scheduler. The package imports no engine
runtime (ADR-0005).
"""
