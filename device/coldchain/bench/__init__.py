"""Wireless benchmark: what does one reading cost on a Telnyx SIM, and what changes it?

harness.py  runs on the device, over the cellular link only: phases of real readings
            sent with different connection strategies and batch sizes, recording every
            request's bytes (TLS-level), latency, and the interface counters.
observe.py  runs somewhere else (a laptop on Wi-Fi), polling the SIM's billed usage from
            the Telnyx Wireless API, so that polling never adds to what it measures.
analyze.py  joins the two into BENCHMARK-ready tables, projections and a chart.
"""
