import asyncio

from datetime import date, datetime
from itertools import product

import pandas as pd
from ib_async import *

from ibkrkit.ibkr_data_store import IbkrDataStore
from .log import log, LogTag


class IbkrOptionChain:
    
    def __init__(self, contract: Contract, max_strike_dist: float, max_dte: int, update_chain_interval: int, excluded_trading_classes: list[str]):
        self.contract = contract
        self.max_strike_dist = max_strike_dist
        self.max_dte = max_dte
        self.update_chain_interval = update_chain_interval
        self.excluded_trading_classes = excluded_trading_classes
        self.started = False

        self._chain_flat = pd.DataFrame()
        self._contract_tickers: dict[tuple, Ticker] = {}
        
        
    @classmethod
    async def create(cls, contract: Contract, max_strike_dist: float = 100.0, max_dte: int = 10, update_chain_interval: int = 60, excluded_trading_classes: list[str] = []) -> 'IbkrOptionChain':
        chain = cls(contract, max_strike_dist, max_dte, update_chain_interval, excluded_trading_classes)
        await chain._start()
        return chain
    
        
    async def _start(self) -> None:
        # Perform the initial update of the chain (will get all desired options)
        await self._update_chain()
        
        # Schedule the chain to be continually updated as the underlying price changes
        async def _update_loop():
            while True:
                if self.started:
                    # A failed refresh must not end the loop: an exception here
                    # would kill this background task silently, and the chain
                    # would stop updating for the rest of the day. Log it and
                    # try again at the next interval instead.
                    try:
                        await self._update_chain()
                    except Exception as e:
                        log(LogTag.WARN, f"Option chain update for {self.contract.symbol} failed, retrying "
                                         f"in {self.update_chain_interval}s: {type(e).__name__}: {e}")
                    await asyncio.sleep(self.update_chain_interval)
        asyncio.create_task(_update_loop())
        self.started = True
        

    async def _update_chain(self) -> None:
        # Request the options chain from IBKR TWS
        chain = IbkrDataStore.req_sec_def_opt_params(self.contract.symbol,
                                                     self.contract.exchange,
                                                     self.contract.secType,
                                                     self.contract.conId)
        
        # Flatten the options chain data into a DataFrame
        rows = []
        for _, row in util.df(chain).iterrows():
            expirations = row['expirations']
            strikes = row['strikes']
            for exp, strike in product(expirations, strikes):
                new_row = row.drop(labels=['expirations', 'strikes']).to_dict()
                new_row['expiration'] = exp
                new_row['strike'] = strike
                rows.append(new_row)
        chain_flat = pd.DataFrame(rows)
        
        # Get last price of underlying in order to filter the options by strike distance
        underlying_ticker = await IbkrDataStore.req_market_data_snapshot(self.contract)
        if underlying_ticker is None:
            raise ValueError(f"Cannot build option chain: IB does not recognise underlying {self.contract}")
        underlying_last = underlying_ticker.last
        
        # Filter the options chain based on max strike distance
        min_strike = underlying_last - self.max_strike_dist
        max_strike = underlying_last + self.max_strike_dist
        chain_flat = chain_flat[(chain_flat['strike'] >= min_strike) & (chain_flat['strike'] <= max_strike)]
        
        # Filter the options chain based on max DTE
        # TODO: Should we assume if its past 1600 EST that we want date > today?
        chain_flat["expiration_dt"] = pd.to_datetime(chain_flat["expiration"], format="%Y%m%d")
        chain_flat = chain_flat[chain_flat["expiration_dt"] <= (datetime.now() + pd.Timedelta(days=self.max_dte))]
        chain_flat["expire_unix"] = chain_flat["expiration_dt"].apply(lambda x: int(x.timestamp()))
        
        # Filter out trading classes that we don't want
        chain_flat = chain_flat[~chain_flat["tradingClass"].isin(self.excluded_trading_classes)]
        
        # Assign the filtered chain to the instance variable 
        self._chain_flat = chain_flat

        # Request the greeks for each option of the options chain
        # This operation can take a few seconds, and will perform better for
        # well-filtered chains using the max_strike_dist and max_dte parameters
        rights = ['P', 'C']
        updated_count = 0
        # IB lists one set of strikes per trading class, shared by all of that
        # class's expirations, so pairing every strike with every expiration
        # can produce contracts that do not exist (e.g. a strike listed for
        # next month's Monday options but not yet for this week's). These are
        # skipped rather than treated as errors, and counted per expiration.
        skipped: dict[str, int] = {}
        total_options = len(self._chain_flat) * 2
        progress_msg = f"Requesting market data for {self.contract.symbol} options..."

        log(LogTag.INFO, progress_msg, current_progress=0, max_progress=total_options)

        for _, opt in self._chain_flat.iterrows():
            for right in rights:
                # Do not fetch this ticker if we already have it!
                # TODO: Currently there is somewhat of a bug here...
                # There will be multiple options with the same key, since the
                # key does not factor in the tradingClass of the options.
                # I need to have a way to account for tradingClass.
                key = (opt["expiration"], opt["strike"], right.lower())
                if key in self._contract_tickers.keys():
                    continue

                updated_count += 1
                
                # Log the progress of the chain update, since fetching all the tickers can take a while
                log(LogTag.INFO, progress_msg, current_progress=updated_count, max_progress=total_options)
                await asyncio.sleep(0.01)

                # Create the contract object and fetch the ticker
                contract = Contract(
                    secType="FOP" if self.contract.secType == "FUT" else "OPT",
                    symbol=self.contract.symbol,
                    lastTradeDateOrContractMonth=opt['expiration'],
                    strike=opt['strike'],
                    right=right,
                    exchange=opt['exchange'],
                    multiplier=opt['multiplier'],
                    tradingClass=opt['tradingClass'],
                )
                if not await self._fetch_option_ticker(contract):
                    expiration = contract.lastTradeDateOrContractMonth
                    skipped[expiration] = skipped.get(expiration, 0) + 1

        log(LogTag.INFO, f"Option chain updated for {self.contract.symbol}; added {updated_count} contracts.")
        if skipped:
            log(LogTag.WARN,
                f"Skipped {sum(skipped.values())} {self.contract.symbol} option contracts that IB did not "
                f"recognise or did not return data for in time: "
                + ", ".join(f"{exp}: {n}" for exp, n in sorted(skipped.items())))
        
        
    async def _fetch_option_ticker(self, contract: Contract) -> bool:
        """
        Start streaming one option and add it to the chain. Returns False, and
        leaves it out of the chain, if IB does not recognise the contract or
        does not answer within 15 seconds. Previously either case raised, and
        one missing strike was enough to crash the whole strategy.
        """
        try:
            async with asyncio.timeout(15):
                ticker = await IbkrDataStore.req_market_data_stream(contract)
        except TimeoutError:
            return False
        if ticker is None:
            return False
        self._contract_tickers[(contract.lastTradeDateOrContractMonth, contract.strike, contract.right.lower())] = ticker
        return True
        

    def get(self, option: Contract, name: str) -> Ticker | None:
        key = (option.lastTradeDateOrContractMonth, option.strike, option.right.lower())
        if not key in self._contract_tickers:
            raise ValueError(f"Option with parameters {key} not in option chain!")
            
        if name in ["delta", "gamma", "vega", "theta", "iv"]:
            return getattr(self._contract_tickers.get(key).modelGreeks, name)
        
        if not hasattr(Ticker(), name):
            raise ValueError(f"Ticker has no attribute '{name}'.")
        return getattr(self._contract_tickers.get(key, None), name)


    def as_df(self) -> pd.DataFrame:
        if not len(self._contract_tickers):
            raise ValueError("No options contracts found in the chain.")
        
        # TODO: If we don't want to use modelGreeks, provide options to use other greek methods (bid, ask, last greeks)
        # Get most recent options price and greeks data from the streams
        calls_data, puts_data = [], []
        for (expiration, strike, right), ticker in self._contract_tickers.items():
            data = {
                    "expiration": expiration,
                    "strike": strike,
                    f"{right}_bid": ticker.bid,
                    f"{right}_ask": ticker.ask,
                    f"{right}_last": ticker.last,
                    f"{right}_volume": ticker.volume,
                    f"{right}_delta": ticker.modelGreeks.delta if ticker.modelGreeks else None,
                    f"{right}_gamma": ticker.modelGreeks.gamma if ticker.modelGreeks else None,
                    f"{right}_vega": ticker.modelGreeks.vega if ticker.modelGreeks else None,
                    f"{right}_theta": ticker.modelGreeks.theta if ticker.modelGreeks else None,
                    f"{right}_iv": ticker.modelGreeks.impliedVol if ticker.modelGreeks else None,
                }
            
            if right == 'c':
                calls_data.append(data)
            elif right == 'p':
                puts_data.append(data)

        # Convert data to DataFrame and merge into one flat DataFrame
        # Do not save this to the instance variable, as the data will soon
        # be out of date
        greeks_df = pd.merge(pd.DataFrame(calls_data), 
                             pd.DataFrame(puts_data), 
                             on=['expiration', 'strike'], 
                             how='outer')
        chain_flat = pd.merge(self._chain_flat, greeks_df, on=['expiration', 'strike'], how='left')
        return chain_flat
            
            
    def find_best_strike_by_delta(self, option_type: str, desired_exp: date, desired_delta: float) -> tuple[float, float, float]:
        chain = self.as_df()
        expiration = desired_exp.strftime("%Y%m%d")
        matched_exp = chain[chain["expiration"] == expiration]
        if len(matched_exp) == 0:
            return None, None, None
    
        delta_col = f"{option_type.lower()}_delta"
        id_best_delta = (matched_exp[delta_col] - desired_delta).abs().idxmin()
        best_delta = matched_exp.loc[id_best_delta]
        best_strike = best_delta['strike']
        return best_strike, best_delta[delta_col], best_delta["tradingClass"]