import logging
import time

log = logging.getLogger("timing")
debug_log = logging.getLogger("timing.debug")


def now():
    return time.perf_counter()


def ms(start, end=None):
    return round(((end or now()) - start) * 1000)


def log_request(endpoint, model, engine, t0, t1, t2, inp, out, full_req=None, full_resp=None):
    log.info(
        "%s model=%s engine=%s queue=%sms exec=%sms total=%sms input=%r output=%r",
        endpoint, model, engine, ms(t0, t1), ms(t1, t2), ms(t0, t2), inp[:200], out[:200],
    )
    if full_req is not None:
        debug_log.debug("%s\nREQUEST: %s\nRESPONSE: %s", endpoint, full_req, full_resp)
