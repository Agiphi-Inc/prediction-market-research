"""A simple realised-volatility model of P(YES), to compare against the market price."""
import math

YEAR_SECONDS = 365 * 24 * 3600.0


def normal_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def realised_vol(spot, window_minutes):
    """Annualised volatility from trailing 1-minute log returns, keyed by timestamp."""
    ts = sorted(spot)
    sq, ok, out = [0.0], [0], {}
    for k in range(1, len(ts)):
        contiguous = ts[k] - ts[k - 1] == 60
        r = math.log(spot[ts[k]] / spot[ts[k - 1]]) if contiguous else 0.0
        sq.append(sq[-1] + r * r)
        ok.append(ok[-1] + (1 if contiguous else 0))
        if k >= window_minutes:
            n = ok[k] - ok[k - window_minutes]
            if n >= 0.8 * window_minutes:
                var = (sq[k] - sq[k - window_minutes]) / n
                out[ts[k]] = math.sqrt(var * YEAR_SECONDS / 60.0)
    return out


def prob_above(spot_price, strike, sigma, seconds_left):
    """P(price ends above strike) under a driftless log-normal model."""
    if not sigma or sigma <= 0 or seconds_left <= 0:
        return None
    return normal_cdf(math.log(spot_price / strike) / (sigma * math.sqrt(seconds_left / YEAR_SECONDS)))
