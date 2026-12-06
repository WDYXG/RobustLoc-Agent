"""Causal packet updates for the hierarchical RSSI state-space model.

State order is position, velocity, sorted beacon intercept deviations, signed
slope deviation, and sorted beacon OU states. Measurement nonlinearity is
linearized at the predicted mean before any use of the packet RSSI.
"""

from math import log, pi

import numpy as np
from scipy.special import logsumexp, roots_genlaguerre


STUDENT_DF = 5.0
_SHAPE = STUDENT_DF / 2
_PRECISION_NODES, _WEIGHTS = roots_genlaguerre(24, _SHAPE - 1)
_WEIGHTS = _WEIGHTS / _WEIGHTS.sum()
# Gamma precision mixture. Rescale the finite quadrature rule to match the
# intended unconditional nugget variance exactly in both likelihood variants.
_VARIANCE_FACTORS = 1 / _PRECISION_NODES
_VARIANCE_FACTORS /= _WEIGHTS @ _VARIANCE_FACTORS


def packet_mean_and_jacobian(mean, beacon_index, anchor_xyz, target_z, intercept, signed_slope,
                             lag_s, *, temporal=True):
    """Log-distance mean, including an attenuated backward velocity offset."""
    n_beacons = (len(mean) - 5) // 2
    slope_index = 4 + n_beacons
    intercept_index = 4 + beacon_index
    ou_index = slope_index + 1 + beacon_index
    slope = signed_slope + mean[slope_index]
    elevation = target_z - anchor_xyz[2]
    offset = mean[:2] + lag_s * mean[2:4] - anchor_xyz[:2]
    squared = float(offset @ offset) + elevation**2
    squared_safe = max(squared, 1e-12)
    log_range = .5 * np.log10(squared_safe)
    value = intercept + mean[intercept_index] + slope * log_range
    row = np.zeros(len(mean))
    if squared > 1e-12:
        row[:2] = slope * offset / (log(10.) * squared)
        row[2:4] = lag_s * row[:2]
    row[intercept_index] = 1.
    row[slope_index] = log_range
    if temporal:
        value += mean[ou_index]
        row[ou_index] = 1.
    return float(value), row


def propagate_ou(mean, covariance, dt_s, noise):
    """Advance independent stationary OU states and their cross-covariances."""
    if dt_s < 0 or not np.isfinite(dt_s):
        raise ValueError('OU observation times must be chronological')
    if dt_s == 0 or noise.process_sd_db == 0:
        return mean, covariance
    start = 5 + (len(mean) - 5) // 2
    decay = -dt_s / noise.time_scale_s
    transition = np.ones(len(mean))
    transition[start:] = np.exp(decay)
    propagated = covariance * np.outer(transition, transition)
    diagonal = np.arange(start, len(mean))
    propagated[diagonal, diagonal] += noise.process_sd_db**2 * (-np.expm1(2 * decay))
    return mean * transition, propagated


def packet_update(mean, covariance, beacon_index, anchor_xyz, target_z, intercept, signed_slope,
                  rssi_dbm, lag_s, noise, *, temporal=True, robust=True):
    """Assimilate one fresh packet and return its approximate prequential density.

    Conditional on each positive Gamma quadrature node, the linearized packet
    observation gives a scalar Gaussian predictive density and Kalman update.
    The returned posterior is the moment-matched Gaussian over the nodes.
    The independent-process ablation retains the same marginal process variance
    as a packet-specific Gaussian contribution and the same nugget mixture.
    """
    value, row = packet_mean_and_jacobian(mean, beacon_index, anchor_xyz, target_z, intercept,
                                          signed_slope, lag_s, temporal=temporal)
    innovation = rssi_dbm - value
    direction = covariance @ row
    projected = max(0., float(row @ direction))
    white_process = 0. if temporal else noise.process_sd_db**2
    white_nugget = noise.nugget_sd_db**2
    if robust:
        variances = projected + white_process + white_nugget * _VARIANCE_FACTORS
        reciprocals = 1. / variances
        log_terms = np.log(_WEIGHTS) - .5 * (np.log(2 * pi * variances) + innovation**2 * reciprocals)
        log_density = float(logsumexp(log_terms))
        weights = np.exp(log_terms - log_density)
        precision = float(weights @ reciprocals)
        spread = float(weights @ (reciprocals - precision)**2)
    else:
        variance = projected + white_process + white_nugget
        precision = 1. / variance
        spread = 0.
        log_density = -.5 * (log(2 * pi * variance) + innovation**2 * precision)
    posterior = mean + direction * (innovation * precision)
    covariance_update = -precision + innovation**2 * spread
    updated = covariance + np.outer(direction, direction) * covariance_update
    return posterior, (updated + updated.T) / 2, log_density
