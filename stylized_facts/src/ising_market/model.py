"""
Ising_model.py

Network-based financial ising model

"""

import numpy as np
import matplotlib.pyplot as plt
import math
import matplotlib.animation as animation
import argparse
import networkx as nx
from scipy import stats
import yfinance as yf
import os
import warnings
import pandas as pd
from numba import njit

FIGURES_DIR= "results/figures"
os.makedirs(FIGURES_DIR,exist_ok=True)

class FinancialIsingModel:
    """
    Two-dimensional Ising model with periodic boundary conditions.

    Conventions
    -----------
    - Spins s_i ∈ {+1, -1}
    - Hamiltonian: H = -J ∑_{⟨ij⟩} s_i s_j
    - Temperature T is measured in units where k_B = 1
    - Energies returned by `total_energy` are total energies (not per spin)
    - Magnetisation M = ∑ s_i
    """

    def __init__(self, N, network_type, T0, kappa, alpha, h0,rng = None):
        """
        N: Number of Agents
        T: Initial Temperature (Uncertainty)
        self.T0: baseline Temperature
        kappa: Price impact factor
        alpha: Volatility feedback strength
        h0: External field (news/macro pressure)

        """
        self.N = N
        self.T = T0
        self.T0 = T0
        self.kappa = kappa # Price impact factor
        self.alpha = alpha #Volatiltiy feedback strenght
        self.h0 = h0 # baseline external field (news/macro pressure)
        self.h = h0  # current external field = h0 + trend term
        self.network_type = network_type
        self.sigma0 = None # baseline volatility for feedback scaling
        self.h_trend = 0.0 # sensitivity of external field to recent returns
        self.use_leverage = False
        self.lev_frac     = 0.1
        self.rng = rng if rng is not None else np.random.default_rng()
        self.sweeps_per_step = 1

        self.spins = None
        self.J = None
        self.m_prev = None
        self.neighbors = {} #adjacency list to store neigbors for faster lookup


        self.price = 100.0 # current price level
        self.track_price = True     # pilots switch this off: exp(kappa*m) per sweep overflows
        self.ret_hist = []          # log-return time series
        self.vol_hist = []          # realised volatility history
        self.T_hist   = []          # effective temperature history
        self.spin_hist= []          # periodic spin snapshots
        self.price_hist = []
        self.m_hist = []


    def initialize_spins(self,start = 'random'):
        if start == 'random':
            spins = self.rng.choice([-1, 1], size=self.N)
        elif start == 'up':
            spins = np.ones(self.N, dtype=int)
        else:
            raise ValueError(f"start must be 'random' or 'up', got {start!r}")
        self.m_prev = 0
        return spins

    def build_network(self, m=3):
        if self.network_type == 'empirical':
            raise RuntimeError(
                "Use build_empirical_network(J) for empirical network type."
            )
        if self.network_type == 'erdos_renyi':
            G = nx.erdos_renyi_graph(self.N, p=0.1)
        elif self.network_type == 'barabasi_albert':
            G = nx.barabasi_albert_graph(self.N, m=m)
        elif self.network_type == 'small_world':
            G = nx.watts_strogatz_graph(self.N, k=6, p=0.1)

        # Adjacency list: O(1) neighbour lookup during simulation
        self.neighbors = {i: list(G.neighbors(i)) for i in G.nodes}

        # Coupling matrix: J[i,j] for connected pairs
        self.J = np.zeros((self.N, self.N))
        for i, j in G.edges:
            w = self.rng.uniform(0.01, 0.05)   # or from empirical data
            self.J[i, j] = w
            self.J[j, i] = w                   # symmetric (undirected network)

    def build_empirical_network(self, J_empirical):
        """
        Load an empirically-derived coupling matrix instead of a random network.
        J_empirical must be an N×N numpy array.
        """
        assert J_empirical.shape == (self.N, self.N), \
            f"J shape {J_empirical.shape} doesn't match N={self.N}"

        self.J = J_empirical.copy()

        # Rebuild adjacency list from non-zero entries in J
        self.neighbors = {
            i: list(np.where(self.J[i] > 0)[0])
            for i in range(self.N)
        }

        n_edges = np.count_nonzero(self.J) // 2
        print(f"  Empirical network loaded: {n_edges} edges")

    def get_neighbors(self,i):
        return self.neighbors[i]

    def flip_probability(self,delta_energy):
        """
        calculate the probability of a spin flip occuring based on the change in energy and temperature for metropolis algorithm

        returns:

        P: probability of spin flip
        """
        P = math.exp(-delta_energy/self.T)
        return P


    def glauber_energy(self):
        """
        Calculate the change in energy for a proposed spin flip at a random site (i,j)

        returns:
        delta_energy: change in energy from proposed spin flip
        (i): coordinate of the spin to be flipped
        """
        i = self.rng.integers(self.N)

        nbrs = self.get_neighbors(i)
        neighbor_field = np.sum(self.J[i, nbrs] * self.spins[nbrs])

        delta_E = 2 * self.spins[i] * (neighbor_field + self.h)
        return delta_E, (i)
        
    def glauber_update(self):
        """
        Perform a single Glauber dynamics update

        returns:
        None: updates the grid in place
        """
        delta_energy, (i) = self.glauber_energy()

        if delta_energy <= 0:
            self.spins[(i)] = -self.spins[(i)]

        elif self.flip_probability(delta_energy) > self.rng.random():
            self.spins[(i)] = -self.spins[(i)]
        
    def market_sentiment(self):
        """Normalised magnetisation: net order imbalance ∈ [-1, +1]"""
        return np.sum(self.spins) / self.N
        

    def compute_return(self):
        # Net order imbalance = magnetisation / N,  range [-1, +1]
        m = np.sum(self.spins) / self.N

        # Log-return proportional to imbalance
        # kappa is price impact — tune to match target volatility level
        r = self.kappa * (m)

        if self.track_price:
            self.price *= np.exp(r)
            self.price_hist.append(self.price)
        self.ret_hist.append(r)
        self.m_hist.append(m)
        # self.m_prev = m
        return r
        
    def update_temperature(self, window=20):
        if len(self.ret_hist) < window:
            return

        # Volatility feedback, flipped and centred: T = T0 * (sigma/sigma0)**(-alpha).
        # High recent vol LOWERS T (more herding). With eps = dln s/dln T < 0 (every mixed regime for
        # J >= 0, h = 0) this is destabilising with loop gain ~ alpha*|eps|; the old rule
        # T0*(1 + alpha*sigma/sigma0) could only damp vol and also lifted T above T0.
        # sigma is measured on m (kappa-free), so sigma0 = calibrate_parameters()['sigma0'] directly;
        # set sweeps_per_step = k so each step is one day.
        sigma = np.std(self.m_hist[-window:])

        if self.sigma0 is None:          # fallback only: baseline from the first full window
            self.sigma0 = sigma if sigma > 0 else 1e-6
            return

        if sigma > 0:
            self.T = self.T0 * (sigma / self.sigma0) ** (-self.alpha)
        self.T_hist.append(self.T)
        self.vol_hist.append(sigma)

    def update_external_field(self, window=10):
        if len(self.ret_hist) < window:
            return

        # Positive recent returns → buy pressure → h > 0
        # h_trend controls sensitivity; keep small (0.1–0.5) initially
        trend  = np.mean(self.ret_hist[-window:])
        self.h = self.h0 + self.h_trend * trend

    def leverage_cascade(self, threshold=0.05):
        # If the last return is a large loss, force long agents to sell
        # Models margin calls / stop-losses / risk-limit breaches
        if len(self.ret_hist) < 2:
            return
        if self.ret_hist[-1] < -threshold:
            long_agents = np.where(self.spins == 1)[0]
            n_forced    = int(self.lev_frac * len(long_agents))
            forced      = self.rng.choice(long_agents, n_forced, replace=False)
            self.spins[forced] = -1              # forced sell

    def magnetic_susceptibility(self, avg_mag, avg_mag_squared):
        """
        Calculate the magnetic susceptibility of the system

        returns:
        chi: magnetic susceptibility
        """
        chi = (avg_mag_squared - avg_mag**2) / (self.N * self.T)
        return chi
    
    def system_energy(self):
        """Total system energy: -0.5 * sum_ij J[i,j] * s_i * s_j"""
        return -0.5 * float(self.spins @ self.J @ self.spins)
    
    def run_sweep(self, record_spins=False):
        # N single-agent update attempts = one Monte Carlo sweep
        for _ in range(self.sweeps_per_step):
            for _ in range(self.N):
                delta_E, i = self.glauber_energy()
                if delta_E <= 0 or self.rng.random() < np.exp(-delta_E / self.T):
                    self.spins[i] = -self.spins[i]

        # Financial updates run once per sweep (not per flip)
        r = self.compute_return()
        self.update_temperature()
        self.update_external_field()
        if self.use_leverage:
            self.leverage_cascade()  # gate behind use_leverage flag

        if record_spins:
            self.spin_hist.append(self.spins.copy())

    def analyse_returns(self):
        r = np.array(self.ret_hist)

        # Kurtosis > 3 → fat tails (S&P500: typically 5–20)
        kurt = stats.kurtosis(r, fisher=False)

        # Jarque-Bera: p < 0.05 → reject normality
        jb_stat, jb_p = stats.jarque_bera(r)

        # Fit Student-t: degrees of freedom ν ~ 3–5 for equities
        nu, mu, sigma = stats.t.fit(r)

        # Volatility clustering: AC of |r_t| should be positive for many lags
        abs_r  = np.abs(r)
        vol_ac = [np.corrcoef(abs_r[:-k], abs_r[k:])[0,1] for k in range(1, 21)]

        # AC of raw r_t should be ~0 (efficient markets)
        ret_ac = [np.corrcoef(r[:-k], r[k:])[0,1] for k in range(1, 21)]

        return {'kurtosis': kurt, 'jb_p': jb_p,
                't_dof': nu,   'vol_ac': vol_ac, 'ret_ac': ret_ac}
    
    def rolling_susceptibility(self, window=50):
        # Per-spin susceptibility from fluctuation-dissipation: chi = (<M^2> - <M>^2) / (N T)
        # = N var(m) / T, with M = N m (REVIEW A5). Peaks near the critical point.
        # Uses the current self.T for every window, so it is exact only at fixed T (alpha = 0);
        # with feedback T moves and detailed balance fails, so chi is only an analogy there.
        chi_ts = []
        m_ts   = np.array([np.mean(s) for s in self.spin_hist])
        for t in range(window, len(m_ts)):
            chi_ts.append(self.N * np.var(m_ts[t-window:t]) / self.T)
        return np.array(chi_ts)

def plot_return_distributions(N=50, T0=1.0, kappa=0.2, n_sweeps=5000,
                               network_type='erdos_renyi',
                               alphas=(0.0, 1.0, 3.0, 6.0),J_matrix=None):
    """
    Run the model at several alpha values and plot return distributions
    against a fitted Gaussian. Shows how volatility feedback fattens tails.
    """

    fig, axes = plt.subplots(1, len(alphas), figsize=(4 * len(alphas), 4),
                             sharey=False)
    fig.suptitle("Return distributions: effect of volatility feedback (α)",
                 fontsize=13)

    for ax, alpha in zip(axes, alphas):

        # Fresh model for each alpha
        model = FinancialIsingModel(
            N=N, network_type=network_type,
            T0=T0, kappa=kappa, alpha=alpha, h0=0.0
        )
        model.spins = model.initialize_spins()
        if J_matrix is not None:
            model.build_empirical_network(J_matrix)
        else:
            model.build_network()

        # Burn-in: let the system reach a stationary state before recording
        for _ in range(200):
            model.run_sweep()

        # Reset histories so burn-in returns don't contaminate the sample
        model.ret_hist   = []
        model.vol_hist   = []
        model.T_hist     = []
        model.price      = 100.0
        model.price_hist = []
        model.m_hist     = []
        # model.sigma0    = None   # re-initialise baseline vol on clean data

        for _ in range(n_sweeps):
            model.run_sweep()

        r = np.array(model.ret_hist)

        # --- Histogram (density=True so it integrates to 1) ---
        ax.hist(r, bins=60, density=True, color='steelblue',
                alpha=0.6, label='Simulated returns')

        # --- Fitted Gaussian overlay ---
        mu, sigma = r.mean(), r.std()
        x = np.linspace(r.min(), r.max(), 400)
        ax.plot(x, stats.norm.pdf(x, mu, sigma),
                color='crimson', linewidth=2, label='Fitted Gaussian')

        # --- Annotations ---
        kurt  = stats.kurtosis(r, fisher=False)   # excess = kurt - 3
        _, jb_p = stats.jarque_bera(r)

        ax.set_title(f"α = {alpha}", fontsize=12)
        ax.set_xlabel("Log return")
        ax.set_ylabel("Density")
        textstr = f"Kurtosis: {kurt:.2f}\nJB p: {jb_p:.3f}"
        ax.text(0.97, 0.95, textstr, transform=ax.transAxes,
                fontsize=9, verticalalignment='top', horizontalalignment='right',
                bbox=dict(boxstyle='round,pad=0.3', facecolor='white', alpha=0.7))
        ax.legend(fontsize=8)


    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR,"return_distributions.png"), dpi=300)
    plt.show()

def plot_volatility_clustering(N=50, T0=1.0, kappa=0.2, n_sweeps=5000,
                                network_type='erdos_renyi',
                                alphas=(0.0, 3.0, 6.0),J_matrix=None):
    """
    Tests for volatility clustering: AC(|r_t|) should be positive and slow-decaying.
    AC(r_t) should be ~0. The gap between them is the signature of clustering.
    """
    fig, axes = plt.subplots(1, len(alphas), figsize=(5 * len(alphas), 4))
    fig.suptitle("Volatility clustering: autocorrelation of returns vs |returns|",
                 fontsize=13)

    for ax, alpha in zip(axes, alphas):
        model = FinancialIsingModel(
            N=N, network_type=network_type,
            T0=T0, kappa=kappa, alpha=alpha, h0=0.0
        )
        model.spins = model.initialize_spins()
        if J_matrix is not None:
            model.build_empirical_network(J_matrix)
        else:
            model.build_network()

        for _ in range(500):          # burn-in
            model.run_sweep()

        model.ret_hist   = []
        model.vol_hist   = []
        model.T_hist     = []
        model.price_hist = []
        model.price      = 100.0
        model.m_hist     = []  

        for _ in range(n_sweeps):
            model.run_sweep()

        results = model.analyse_returns()
        lags = range(1, 21)

        ax.plot(lags, results['vol_ac'], 'o-', color='steelblue',
                linewidth=2, markersize=4, label='AC of |rₜ| (vol clustering)')
        ax.plot(lags, results['ret_ac'], 's--', color='crimson',
                linewidth=2, markersize=4, label='AC of rₜ (return)')
        ax.axhline(0, color='black', linewidth=0.8, linestyle=':')

        # Significance bands: ±1.96/√n
        sig = 1.96 / np.sqrt(n_sweeps)
        ax.axhline( sig, color='gray', linewidth=0.8, linestyle='--', alpha=0.5)
        ax.axhline(-sig, color='gray', linewidth=0.8, linestyle='--', alpha=0.5)

        ax.set_title(f"α = {alpha}", fontsize=12)
        ax.set_xlabel("Lag (sweeps)")
        ax.set_ylabel("Autocorrelation")
        ax.set_ylim(-0.15, 0.5)
        ax.legend(fontsize=8)

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR,"volatility_clustering.png"), dpi=300)
    plt.show()

def plot_susceptibility_vs_returns(N=50, T0=1.0, kappa=0.2,
                                    n_sweeps=2000, alpha=3.0,
                                    network_type='erdos_renyi', J_matrix=None):
    """
    Plots rolling susceptibility aligned with returns.
    Tests whether chi spikes precede large market moves.
    """
    model = FinancialIsingModel(
        N=N, network_type=network_type,
        T0=T0, kappa=kappa, alpha=alpha, h0=0.0
    )
    model.spins = model.initialize_spins()
    if J_matrix is not None:
        model.build_empirical_network(J_matrix)
    else:
        model.build_network()

    for _ in range(500):
        model.run_sweep()

    model.ret_hist   = []
    model.vol_hist   = []
    model.T_hist     = []
    model.spin_hist  = []
    model.price_hist = []
    model.price      = 100.0
    model.h_hist     = []

    # record_spins=True every sweep — needed for rolling_susceptibility
    for _ in range(n_sweeps):
        model.run_sweep(record_spins=True)

    chi = model.rolling_susceptibility(window=50)

    # Align: chi starts at index 50 of spin_hist
    ret_array = np.array(model.ret_hist)
    aligned_rets = ret_array[50:]           # match chi length

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 6), sharex=True)
    fig.suptitle(f"Rolling susceptibility vs returns  (α={alpha})", fontsize=13)

    sweeps = np.arange(len(chi))

    ax1.plot(sweeps, chi, color='darkorange', linewidth=1.2)
    ax1.set_ylabel("Susceptibility χ")
    ax1.set_title("Rolling susceptibility — peaks signal fragility")
    ax1.grid(alpha=0.3)

    ax2.plot(sweeps, aligned_rets, color='steelblue', linewidth=0.8)
    ax2.set_ylabel("Log return")
    ax2.set_xlabel("Sweep")
    ax2.set_title("Log returns")
    ax2.grid(alpha=0.3)

    # Shade large negative return events so you can visually check
    # whether chi spikes preceded them
    threshold = np.percentile(aligned_rets, 1)   # bottom 1% = extreme moves
    for i, r in enumerate(aligned_rets):
        if r < threshold:
            ax1.axvline(i, color='red', alpha=0.3, linewidth=0.8)
            ax2.axvline(i, color='red', alpha=0.3, linewidth=0.8)

    plt.tight_layout()
    plt.savefig(os.path.join(FIGURES_DIR,"susceptibility_vs_returns.png"), dpi=300)
    plt.show()

def fetch_market_data(tickers, start='2005-01-01', end='2008-01-01'):
    """
    Download adjusted close prices and compute log returns.
    Returns the return DataFrame and correlation matrix.
    """
    print(f"Downloading {len(tickers)} tickers from {start} to {end}...")
    prices = yf.download(tickers, start=start, end=end, 
                         auto_adjust=True, progress=False)['Close']
    
    # Drop any tickers that failed to download
    prices = prices.loc[:, prices.notna().all()]
    valid_tickers = list(prices.columns)
    if len(valid_tickers) < len(tickers):
        dropped = set(tickers) - set(valid_tickers)
        print(f"  Warning: dropped {dropped} (no data)")

    rets = np.log(prices / prices.shift(1)).dropna()
    print(f"  {len(valid_tickers)} tickers, {len(rets)} trading days")
    return rets, valid_tickers

def build_empirical_J(rets, threshold=0.3,normalize=True,verbose=True):
    """
    Build coupling matrix from return correlations.
    Only keeps pairs with correlation above threshold — sparse financial network.
    Returns J matrix, the full correlation matrix, and edge count.
    """
    C = rets.corr().values
    N = C.shape[0]

    J = np.where(C > threshold, C, 0.0)
    np.fill_diagonal(J, 0.0)

    if normalize:
        nonzero = J[J>0]
        if len(nonzero) > 0:
            J = J * (0.1 / nonzero.mean())


    # an isolated stock has zero local field, so Metropolis flips it on every attempt (dE = 0):
    # pure noise in m that doesn't depend on T (REVIEW A4)
    isolated = np.flatnonzero(np.count_nonzero(J, axis=1) == 0)
    if len(isolated) > 0:
        names = [str(c) for c in np.asarray(rets.columns)[isolated]]
        warnings.warn(f"{len(isolated)} of {N} stocks have no coupling above threshold "
                      f"{threshold} and will flip on every attempt: {names}",
                      UserWarning, stacklevel=2)

    n_edges = np.count_nonzero(J) // 2
    density = n_edges / (N * (N - 1) / 2)
    if verbose:
        print(f"  Network: N={N}, edges={n_edges}, density={density:.2%}, "
          f"threshold={threshold}")
    return J, C

@njit(cache=True)
def _metropolis_pilot(J, T, spins, n_burn, n_record, seed):
    """Compiled pilot dynamics (alpha = 0, h = 0), identical to run_sweep:
    N random-site Metropolis attempts per sweep; returns m after each recorded sweep."""
    np.random.seed(seed)
    s = spins.copy()
    N = s.shape[0]
    m = np.empty(n_record)
    for t in range(n_burn + n_record):
        for _ in range(N):
            i = np.random.randint(N)
            f = 0.0
            for j in range(N):
                if j != i:   # J_ii s_i^2 is a constant in H, so it can't enter dE (REVIEW A3)
                    f += J[i, j] * s[j]
            dE = 2.0 * s[i] * f
            if dE <= 0.0 or np.random.random() < np.exp(-dE / T):
                s[i] = -s[i]
        if t >= n_burn:
            m[t - n_burn] = s.sum() / N
    return m

def _run_pilot(J,T0,rng,start,n_burn,n_pilot):
    """alpha = 0, h = 0 pilot run: m after each of n_pilot sweeps (after n_burn burn-in sweeps).
    Initial spins and the kernel seed both come from rng, so runs stay reproducible per (seed, i_T0, seed_id, start)."""
    N = J.shape[0]
    if start == 'random':
        spins = rng.choice([-1.0, 1.0], size=N)
    elif start == 'up':
        spins = np.ones(N)
    else:
        raise ValueError(f"start must be 'random' or 'up', got {start!r}")
    seed = int(rng.integers(2**31 - 1))
    return _metropolis_pilot(np.ascontiguousarray(J, dtype=np.float64), float(T0), spins, n_burn, n_pilot, seed)

def _acf(x):
    """Normalised autocorrelation of an already mean-centred series, lags 0..n-1.
    FFT version of np.correlate(x, x, 'full')[n-1:] / sum(x**2): O(n log n) instead of O(n^2)."""
    n = len(x)
    f = np.fft.rfft(x, 2 * n)
    r = np.fft.irfft(f * np.conj(f), 2 * n)[:n]
    return r / r[0]

THIN_C = 3.0   # thinning interval k = ceil(THIN_C * p75 of tau_int over a row's converged runs)

# run-quality thresholds, shared by aggregate_by_T0 (which rows may feed eps) and select_T0
MIN_FRAC_CONVERGED = 0.75
MAX_FRAC_Z_HIGH    = 0.10
MIN_N_EFF_PER_RUN  = 50

def thinned_stats(m, k, window):
    """Lag-1 autocorrelation and mean rolling std (over `window` samples) of m sampled every k sweeps."""
    x = m[::k]
    xc = x - x.mean()
    ac1 = float(xc[:-1] @ xc[1:] / (xc @ xc))
    s = np.lib.stride_tricks.sliding_window_view(x, window).std(axis=1).mean() if len(x) >= window else np.nan
    return ac1, s

def compute_run_stats(m):
    """
    Per-run statistics that do not depend on the thinning interval: RMS magnetisation, Binder ratio,
    order parameter, ACF, integrated correlation time (Sokal window, c = 6), zero-mean test.
    The thinning interval is chosen per T0 row in aggregate_by_T0, so s and the thinned
    autocorrelation are computed there (thinned_stats).
    """
    sokal_constant = 6
    m_c = m - np.mean(m) # mean centred m
    sigma_m = np.sqrt(np.mean(m**2))
    R = np.mean(m**4)/(np.mean(m**2)**2) # Binder cumulant, essentially the kurtosis of the magnetisation distribution
    q = abs(np.mean(m))/sigma_m # order parameter, essentially the mean magnetisation normalised by the RMS magnetisation
    acf = _acf(m_c)
    max_lag = min(len(acf)-1,len(m)//50)

    tau_int = 0
    converged = False

    for W in range(1,max_lag):
        tau_int = 0.5 + acf[1:W+1].sum()
        if W >= sokal_constant * tau_int:
            converged = True
            break

    z = abs(np.mean(m))/(np.std(m)*np.sqrt(2*tau_int/len(m))) # zero-mean test statistic

    return {
    'sigma_m': sigma_m,
    'R': R,
    'q': q,
    'mean_m': np.mean(m),
    'acf': acf,
    'tau_int': tau_int,
    'converged': converged,
    'z': z,
    }

def mean_se(values):
    values = np.asarray(values)
    return values.mean(), values.std(ddof=1)/np.sqrt(len(values))

def eps_at_k(groups, ln_T0s, k, window):
    """eps = d ln s / d ln T0 at thinning interval k: OLS of per-run ln s_k on ln T0.
    groups: one list of runs (dicts with 'm') per temperature; ln_T0s: ln T0 of each group.
    Returns (slope, SE)."""
    x, y = [], []
    for ln_T0, group in zip(ln_T0s, groups, strict=True):
        for r in group:
            _, s = thinned_stats(r['m'], k, window)
            if np.isfinite(s) and s > 0:
                x.append(ln_T0); y.append(np.log(s))
    x, y = np.array(x), np.array(y)
    X = np.column_stack([np.ones_like(x), x])
    beta = np.linalg.lstsq(X, y, rcond=None)[0]
    resid = y - X @ beta
    cov = (resid @ resid / (len(y) - 2)) * np.linalg.inv(X.T @ X)
    return beta[1], np.sqrt(cov[1, 1])

def aggregate_by_T0(runs, n_pilot, window):
    """
    Collapses runs lists into one summary row per T0: equilibration check, pooled sigma_m/R/q/s, n_eff,
    thinning interval k, thinned lag-1 AC, and epsilon = d ln s / d ln T0 measured at that row's k.
    """
    from collections import defaultdict

    # group by T0
    by_T0 = defaultdict(list)
    for run in runs:
        by_T0[run['i_T0']].append(run)

    rows = []

    for i_T0 in sorted(by_T0):
        group = by_T0[i_T0]
        T0 = group[0]['T0']

        # split by start
        random_runs = [r for r in group if r['start']=='random']
        up_runs = [r for r in group if r['start']=='up']

        # one thinning interval per row, from tau_int (not from the 0.1 threshold the test checks)
        taus = [r['tau_int'] for r in group if r['converged']]
        k = int(np.ceil(THIN_C * np.percentile(taus, 75))) if len(taus) >= 2 else np.nan
        for r in group:
            r['ac1_k'], r['s_k'] = thinned_stats(r['m'], k, window) if np.isfinite(k) else (np.nan, np.nan)

        # equilibriation check. With fewer than 2 runs per start the SE is NaN and the comparison
        # below is always False, so agreement can't be shown: fail closed (REVIEW A1).
        equilibrated = len(random_runs) >= 2 and len(up_runs) >= 2
        for key in ("sigma_m", 'R'):
            m_r, se_r = mean_se([r[key] for r in random_runs])
            m_u, se_u = mean_se([r[key] for r in up_runs])
            if abs(m_r - m_u) > 2 * np.sqrt(se_r**2 + se_u**2):
                equilibrated = False

        s_random = [r['s_k'] for r in random_runs if np.isfinite(r['s_k'])]
        s_up = [r['s_k'] for r in up_runs if np.isfinite(r['s_k'])]
        if len(s_random) >= 2 and len(s_up) >= 2:
            m_r, se_r = mean_se(s_random)
            m_u, se_u = mean_se(s_up)
            if abs(m_r - m_u) > 2 * np.sqrt(se_r**2 + se_u**2):
                equilibrated = False

        pooled = random_runs + up_runs
        sigma_m_mean,sigma_m_se = mean_se([r['sigma_m'] for r in pooled])
        R_mean, R_se             = mean_se([r['R'] for r in pooled])
        q_mean, q_se             = mean_se([r['q'] for r in pooled])

        s_vals = [r['s_k'] for r in pooled if np.isfinite(r['s_k'])]
        n_s_valid = len(s_vals)
        if n_s_valid >= 2:
            s_mean, s_se = mean_se(s_vals)
        elif n_s_valid == 1:
            s_mean, s_se = s_vals[0], np.nan
        else:
            s_mean, s_se = np.nan, np.nan

        n_eff = sum(n_pilot / (2 * r['tau_int']) for r in pooled if r['tau_int'] > 0)

        frac_converged = np.mean([r['converged'] for r in pooled])
        frac_z_high = np.mean([not (r['z'] <= 3) for r in pooled ])
        # pooled SIGNED lag-1 autocorrelation at the row's k (mean of |.| has a noise floor)
        ac1_vals = [r['ac1_k'] for r in pooled if np.isfinite(r['ac1_k'])]
        if len(ac1_vals) >= 2:
            ac1_mean, ac1_se = mean_se(ac1_vals)
        else:
            ac1_mean, ac1_se = np.nan, np.nan

        rows.append({
            'i_T0': i_T0, 'T0': T0, 'equilibrated': equilibrated,
            'sigma_m_mean': sigma_m_mean, 'sigma_m_se': sigma_m_se,
            'R_mean': R_mean, 'R_se': R_se,
            'q_mean': q_mean, 'q_se': q_se,
            's_mean': s_mean, 's_se': s_se, 'n_s_valid': n_s_valid,
            'n_eff': n_eff, 'frac_converged': frac_converged,
            'frac_z_high':frac_z_high, 'ac1_mean':ac1_mean, 'ac1_se':ac1_se,
            'k':k,'n_runs': len(pooled),
        })

    T0_table = pd.DataFrame(rows).sort_values('i_T0').reset_index(drop=True)

    # rows whose runs can be trusted to feed eps (thinning and eps itself are not required here)
    T0_table['valid_run'] = (T0_table.equilibrated
                             & (T0_table.frac_converged >= MIN_FRAC_CONVERGED)
                             & (T0_table.frac_z_high <= MAX_FRAC_Z_HIGH)
                             & (T0_table.n_eff / T0_table.n_runs >= MIN_N_EFF_PER_RUN))

    # eps at each row's own k: OLS of per-run ln s_k on ln T0 over the row and its valid neighbours.
    # (np.gradient's central difference ignored the row's own s and used invalid neighbours at other k.)
    ln_T0 = np.log(T0_table.T0.values)
    groups = [by_T0[i] for i in T0_table.i_T0]
    eps_mean_col, eps_se_col, eps_rows_col = [], [], []
    for p in range(len(T0_table)):
        k = T0_table.k[p]
        use = [q for q in (p - 1, p, p + 1) if 0 <= q < len(T0_table) and T0_table.valid_run[q]]
        if not (T0_table.valid_run[p] and np.isfinite(k) and len(use) >= 2):
            eps_mean_col.append(np.nan); eps_se_col.append(np.nan); eps_rows_col.append('')
            continue
        eps, eps_se = eps_at_k([groups[q] for q in use], [ln_T0[q] for q in use], int(k), window)
        eps_mean_col.append(eps); eps_se_col.append(eps_se)
        eps_rows_col.append(','.join(str(int(T0_table.i_T0[q])) for q in use))

    T0_table['eps_mean'] = eps_mean_col
    T0_table['eps_se']   = eps_se_col
    T0_table['eps_rows'] = eps_rows_col

    return T0_table

def select_T0(T0_table,
              max_frac_z_high=MAX_FRAC_Z_HIGH, min_frac_converged=MIN_FRAC_CONVERGED, min_frac_s_valid=0.75,
              max_ac1=0.10, ac1_sigma=2.0, min_n_eff_per_run=MIN_N_EFF_PER_RUN, eps_sigma=2.0,
              verbose=True):
    required = {'i_T0', 'T0', 'equilibrated', 'frac_converged', 'n_s_valid', 'n_eff',
            'ac1_mean', 'ac1_se', 'frac_z_high', 'eps_mean', 'eps_se', 'k', 'n_runs'}
    missing = required - set(T0_table.columns)
    if missing:
        raise KeyError(f"T0_table is missing columns: {missing}")

    n_runs = T0_table.n_runs
    frac_s_valid = T0_table.n_s_valid/n_runs
    n_eff_per_run = T0_table.n_eff/n_runs
    # flipped feedback needs eps < 0: upper confidence bound below zero
    eps_ucb = T0_table.eps_mean + eps_sigma * T0_table.eps_se

    criteria = pd.DataFrame({
        'equilibrated':T0_table.equilibrated,
        'converged': T0_table.frac_converged >= min_frac_converged,
        's_valid': frac_s_valid >= min_frac_s_valid,
        'n_eff': n_eff_per_run >= min_n_eff_per_run,
        'thinning': (T0_table.ac1_mean.abs() + ac1_sigma * T0_table.ac1_se) <= max_ac1,
        'zero_mean': T0_table.frac_z_high <= max_frac_z_high,
        'eps_defined': np.isfinite(T0_table.eps_mean) & np.isfinite(T0_table.eps_se),
        'eps_negative': eps_ucb < 0,
    }, index = T0_table.index)

    survivors = criteria.all(axis=1)
    first_failure = (~criteria).idxmax(axis=1)
    first_failure[survivors] = 'none'

    if not survivors.any():
        winner_idx = None
        winner_row = None
        k = None
        T0_winner = None
    else:
        winner_idx = eps_ucb.where(survivors).idxmin()   # strongest confidently-negative eps
        winner_row = T0_table.loc[winner_idx]
        assert np.isfinite(winner_row.k), "survivor row has undefined k — check converged criterion"
        k = int(winner_row.k)
        T0_winner = winner_row.T0
        i_T0_winner = int(winner_row.i_T0)

    if verbose:
        report = pd.DataFrame({
            'T0': T0_table.T0,
            'survivor': survivors,
            'first_failure': first_failure,
            'eps_ucb': eps_ucb,
        })
        print(report.to_string(index=False))
        if winner_idx is not None:
            print(f"\nSelected T0={T0_winner:.4f} (i_T0={winner_row.i_T0}), "
                  f"k={k}, eps_ucb={eps_ucb[winner_idx]:.3f}")
        else:
            print("\nNo T0 satisfies all criteria.")

    result = {
        'T0': T0_winner,
        'i_T0': i_T0_winner if winner_idx is not None else None,
        'k': k,
        'row': winner_row,
        'criteria': criteria,
    }

    return result

def calibrate_parameters(rets, J_empirical,
                          T0_search=None, n_pilot=10000, n_seeds=8,
                          n_burn=2000,seed=42,window=20):
    """
    Calibrates T0, the clock k (sweeps per day) and sigma0 from pilot runs at alpha = 0.

    T0_search:  list of T0 values to scan; auto-set if None
    n_pilot:    sweeps per pilot run

    Returns dict with T0, k, sigma0 and diagnostics. The return scale (r = scale * m) is not
    calibrated here: every downstream statistic is scale-free, so it is left to the caller
    (REVIEW A6). rets is used only for the reported mean daily vol (sigma_empirical).
    """
    # --- Step 1: measure empirical baseline vol (reported only) ---
    sigma_empirical = rets.std().mean()   # mean daily vol across tickers
    print(f"\nEmpirical mean daily vol: {sigma_empirical:.4f}")

    # --- Step 2: scan T0 across the crossover ---
    # Returns are kappa*m, so the alpha=0 return kurtosis is R_mean (1.0 frozen -> 3.0 deep disordered).
    # With the flipped feedback the admissible rows are on the mixed (hot) side, so the grid
    # runs to 1.30*lambda; same log spacing as the old 0.35-0.85 grid.

    lam = np.linalg.eigvalsh(J_empirical).max() # mean-field crossover estimate
    if T0_search is None:
        T0_search = np.geomspace(0.35*lam, 1.30*lam, 13)
    print(f"lambda_max(J) = {lam:.4f}")
    print(f"Scanning T0 in {T0_search.round(4)}")

    runs = []
    for i_T0,T0 in enumerate(T0_search):
        for seed_id in range(n_seeds):
            for start in ['random','up']:
                run_rng = np.random.default_rng([seed, i_T0, seed_id, 0 if start == 'random' else 1])
                m = _run_pilot(J_empirical, T0, run_rng, start, n_burn, n_pilot)
                runs.append({'T0': T0, 'i_T0': i_T0, 'seed_id': seed_id, 'start': start, 'm': m})

    print(f"\n{len(runs)} pilot runs completed.")

    for run in runs:
        run.update(compute_run_stats(run['m']))

    T0_table = aggregate_by_T0(runs, n_pilot, window)
    selection = select_T0(T0_table)
    row = selection['row']

    return {
        'T0':              selection['T0'],
        'k':               selection['k'],                       # sweeps per day -> model.sweeps_per_step
        'sigma0':          None if row is None else row.s_mean,  # baseline rolling std of m at k -> model.sigma0
        'runs':            runs,
        'T0_table':        T0_table,
        'selection':       selection,
        'T0_search':       T0_search,
        'lam':             lam,
        'sigma_empirical': sigma_empirical,
    }   


@njit(cache=True)
def _deploy_kernel(J, T0, k, alpha, sigma0, spins, n_days, n_burn, seed, window, T_lo, T_hi):
    """Compiled deployed model (h = 0, no leverage): k Metropolis sweeps per day, then the flipped,
    centred feedback T = T0*(sigma/sigma0)**(-alpha) with sigma = std of the last `window` daily m.
    Returns daily m, daily T, and how many recorded days T was clipped to [T_lo, T_hi]."""
    np.random.seed(seed)
    s = spins.copy()
    N = s.shape[0]
    m_out = np.empty(n_days)
    T_out = np.empty(n_days)
    clip = 0
    buf = np.zeros(window)
    T = T0
    for d in range(n_burn + n_days):
        for _ in range(k * N):
            i = np.random.randint(N)
            f = 0.0
            for j in range(N):
                if j != i:   # J_ii s_i^2 is a constant in H, so it can't enter dE (REVIEW A3)
                    f += J[i, j] * s[j]
            dE = 2.0 * s[i] * f
            if dE <= 0.0 or np.random.random() < np.exp(-dE / T):
                s[i] = -s[i]
        m = s.sum() / N
        buf[d % window] = m
        c = 0
        if d >= window - 1:
            sig = buf.std()
            if sig > 0.0:
                T = T0 * (sig / sigma0) ** (-alpha)
            if T < T_lo:
                T = T_lo; c = 1
            elif T > T_hi:
                T = T_hi; c = 1
        if d >= n_burn:
            m_out[d - n_burn] = m
            T_out[d - n_burn] = T
            clip += c
    return m_out, T_out, clip

def simulate_deployed(J, T0, k, alpha, sigma0, n_days, n_burn=500, rng=None, kappa=1.0, window=20, T_clip=(0.05, 20.0)):
    """
    Run the calibrated model for n_days days of k sweeps with the flipped, centred feedback.
    Same dynamics as FinancialIsingModel with sweeps_per_step = k, h = 0, use_leverage = False, compiled.
    sigma0: baseline rolling std of m at k (calibrate_parameters()['sigma0']).
    Returns r = kappa*m per day, m, T per day, and the fraction of days T hit the clip (should be 0).
    """
    rng = rng if rng is not None else np.random.default_rng()
    N = J.shape[0]
    spins = rng.choice([-1.0, 1.0], size=N)
    seed = int(rng.integers(2**31 - 1))
    m, T, clip = _deploy_kernel(np.ascontiguousarray(J, dtype=np.float64), float(T0), int(k), float(alpha),
                                float(sigma0), spins, int(n_days), int(n_burn), seed, int(window),
                                T_clip[0] * T0, T_clip[1] * T0)
    return {'r': kappa * m, 'm': m, 'T': T, 'clip_frac': clip / n_days}

def stylised_facts(r, max_lag=20):
    """
    Return-level stylised facts. Targets for daily equity returns: kurtosis 5-20 (3 = Gaussian),
    Student-t dof 3-5, AC(r) ~ 0 at all lags, AC(|r|) positive and slowly decaying.
    """
    r = np.asarray(r)
    a = np.abs(r - r.mean())

    def ac(x, L):
        xc = x - x.mean()
        return float(xc[:-L] @ xc[L:] / (xc @ xc))

    return {
        'kurtosis':    stats.kurtosis(r, fisher=False),
        'jb_p':        stats.jarque_bera(r)[1],
        't_dof':       stats.t.fit(r)[0],          # diverges (Gaussian limit) when kurtosis < 3
        'ac_r1':       ac(r, 1),
        'ac_r_mean':   np.mean([ac(r, L) for L in range(1, max_lag + 1)]),
        'ac_abs1':     ac(a, 1),
        'ac_abs_mean': np.mean([ac(a, L) for L in range(1, max_lag + 1)]),
        'ac_abs_last': ac(a, max_lag),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=
            "Network-based financial ising model"
        )

    # --- System parameters ---
    parser.add_argument(
        "-N", "--size",
        type=int,
        default=50,
        metavar="N",
        help="Linear lattice size. The system contains N×N spins."
    )

    parser.add_argument(
        "-T", "--temperature",
        type=float,
        default=2.5,
        metavar="T",
        help=(
            "Temperature of the system (Units of K_B T). "
            "For temperature sweeps, this value is used as the initial temperature."
        )
    )

    parser.add_argument("--network", choices=["erdos_renyi","barabasi_albert","small_world"],
                        default="erdos_renyi")
    parser.add_argument("--kappa",  type=float, default=0.01,
                        help="Price impact coefficient")
    parser.add_argument("--alpha",  type=float, default=0.0,
                        help="Volatility feedback strength (0 = no feedback)")
    parser.add_argument("--h0",     type=float, default=0.0,
                        help="Initial external field (news/macro pressure)")

    # --- Execution mode ---
    parser.add_argument(
        "--mode",
        choices=["run", "animate", "plot"],
        default="animate",
        help=(
            "Execution mode:\n"
            "  run     – run simulation, collect data, plot and store results\n"
            "  animate – animate lattice evolution at fixed temperature\n"
            "  plot    – plot previously stored data from CSV files"
        )
    )

    # --- Output options ---

    args = parser.parse_args()

    

    TICKERS = [
        # =========================
        # Technology
        # =========================
        'AAPL', 'MSFT', 'INTC', 'CSCO', 'IBM', 'ORCL', 'TXN',
        'AMD', 'ADBE', 'AMAT', 'ADI', 'ADSK', 'APH', 'BRCM',
        'CA', 'CTSH', 'DELL', 'EMC', 'ERTS', 'FIS', 'FISV',
        'HPQ', 'HIT', 'JDSU', 'JNPR', 'KLAC', 'LLTC', 'LRCX',
        'MCHP', 'MRVL', 'MSI', 'MXIM', 'NTAP', 'NVDA', 'PAYX',
        'QCOM', 'RIMM', 'SNDK', 'STX', 'SYMC', 'TER', 'VRSN',
        'WDC', 'XLNX', 'XRX',

        # =========================
        # Financials
        # =========================
        'JPM', 'BAC', 'C', 'WFC', 'GS', 'MS', 'USB', 'PNC',
        'COF', 'AIG', 'MET', 'PRU', 'ALL', 'TRV', 'AFL',
        'BK', 'STT', 'NTRS', 'FITB', 'KEY', 'RF', 'HBAN',
        'BBT', 'CMA', 'ZION', 'MTB', 'STI', 'ETFC', 'SCHW',
        'AMTD', 'CME', 'ICE', 'NYX', 'LEH', 'MER', 'WB',
        'WM', 'CB', 'ACE',

        # =========================
        # Energy
        # =========================
        'XOM', 'CVX', 'COP', 'SLB', 'HAL', 'OXY', 'VLO',
        'MPC', 'PSX', 'EOG', 'APA', 'DVN', 'MRO', 'HES',
        'NOV', 'BHI', 'XTO', 'RIG', 'DO', 'SUN',

        # =========================
        # Healthcare / Pharma
        # =========================
        'JNJ', 'PFE', 'MRK', 'ABT', 'LLY', 'BMY', 'AMGN',
        'GILD', 'BIIB', 'CELG', 'GENZ', 'MDT', 'SYK', 'BSX',
        'BDX', 'BAX', 'ZMH', 'ISRG', 'VAR', 'XRAY',
        'UNH', 'AET', 'CI', 'HUM', 'WLP',
        'HSP', 'MHS', 'WYE', 'SGP', 'WPI',

        # =========================
        # Consumer Staples
        # =========================
        'WMT', 'COST', 'TGT', 'HD', 'LOW', 'MCD', 'SBUX',
        'KO', 'PEP', 'MO', 'PM', 'KFT', 'GIS', 'K',
        'CL', 'CLX', 'PG', 'EL', 'AVP', 'CPB', 'CAG',
        'KMB', 'ADM', 'HSY', 'MKC', 'SYY', 'WAG',

        # =========================
        # Consumer Discretionary
        # =========================
        'DIS', 'TWX', 'CMCSA', 'DTV', 'FO', 'CBS', 'NWS',
        'NWSA', 'VIA', 'VIAB',
        'F', 'GM', 'AN', 'AZO', 'ORLY', 'GPC',
        'BBY', 'CCL', 'RCL', 'NCLH',
        'NKE', 'RL', 'TJX', 'ROST', 'GPS',
        'MHK', 'WHR', 'PHM', 'LEN', 'DHI',
        'MAR', 'HOT', 'H', 'WYNN', 'MGM',
        'YUM', 'DRI', 'SNI', 'FOXA',

        # =========================
        # Industrials
        # =========================
        'GE', 'CAT', 'MMM', 'BA', 'HON', 'UTX', 'DE',
        'EMR', 'ETN', 'DOV', 'ITW', 'ROK', 'PH',
        'CMI', 'PCAR', 'IR', 'SWK', 'TXT',
        'GD', 'LMT', 'NOC', 'RTN', 'COL',
        'CSX', 'NSC', 'UNP', 'FDX', 'UPS',
        'WM', 'RSG', 'R', 'FAST', 'CTAS',
        'PWR', 'FLR', 'JEC', 'GWW', 'MAS',

        # =========================
        # Materials
        # =========================
        'DD', 'DOW', 'ECL', 'APD', 'PX', 'SHW',
        'PPG', 'NUE', 'STLD', 'AA', 'FCX',
        'IP', 'PKG', 'SEE', 'BLL', 'CF', 'MOS',
        'VMC', 'MLM',

        # =========================
        # Telecom / Communication
        # =========================
        'T', 'VZ', 'CTL', 'LVLT',
        'Q', 'S', 'PCS',
        'TMX', 'TWX', 'CMCSA', 'DISH',

        # =========================
        # Utilities
        # =========================
        'NEE', 'DUK', 'SO', 'D', 'EXC', 'AEP',
        'ED', 'PEG', 'FE', 'ETR', 'PPL',
        'XEL', 'SRE', 'PCG', 'EIX', 'AES',
        'CMS', 'DTE', 'NI', 'SCG', 'CNP',

        # =========================
        # Real Estate / REITs
        # =========================
        'PLD', 'SPG', 'VNO', 'EQR', 'AVB', 'PSA',
        'HCP', 'HCN', 'BXP', 'VTR', 'WY',
        'FRT', 'REG', 'ARE', 'SLG'
    ]

    rets, valid_tickers = fetch_market_data(
        TICKERS, start='2005-01-01', end='2008-01-01'
    )
    N = len(valid_tickers)

    J_emp, corr = build_empirical_J(rets)

    lam = np.linalg.eigvalsh(J_emp).max() 

    result = calibrate_parameters(rets, J_emp,n_pilot=50000,n_burn=10000)
    assert 'T0_table' in result and 'selection' in result
    print(result['T0_table'][['T0','equilibrated','frac_converged','eps_mean']])

    if result['selection']['T0'] is not None:
        print(f"Selected T0 = {result['T0']:.4f}, k = {result['k']}, "
              f"sigma0 = {result['sigma0']:.4f}")
        sim = simulate_deployed(J_emp, result['T0'], result['k'],alpha=0.4,sigma0=result['sigma0'],n_days=10000)
        print(stylised_facts(sim["r"]))

