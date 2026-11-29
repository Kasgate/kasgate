/**
 * Atomic session spend tracker, matching packages/mcp-server/kasgate_mcp/budget.py.
 *
 * Reservations are taken against the quoted price before anything is signed. A failed
 * call releases its reservation; a successful call commits the reserved (quoted) amount.
 */
import { BudgetExceededError, ConfigurationError, PriceCapExceededError } from "./errors.js";

export interface BudgetSnapshot {
  perCallMaxSompi: bigint;
  sessionCapSompi: bigint;
  spentSompi: bigint;
  reservedSompi: bigint;
  remainingSompi: bigint;
}

export class SpendBudget {
  readonly perCallMaxSompi: bigint;
  readonly sessionCapSompi: bigint;
  spentSompi = 0n;
  reservedSompi = 0n;
  #chain: Promise<void> = Promise.resolve();

  constructor(perCallMaxSompi: bigint, sessionCapSompi: bigint) {
    if (perCallMaxSompi <= 0n) {
      throw new ConfigurationError("per_call_max_sompi must be a positive integer");
    }
    if (sessionCapSompi <= 0n) {
      throw new ConfigurationError("session_cap_sompi must be a positive integer");
    }
    this.perCallMaxSompi = perCallMaxSompi;
    this.sessionCapSompi = sessionCapSompi;
  }

  get remainingSompi(): bigint {
    const left = this.sessionCapSompi - this.spentSompi - this.reservedSompi;
    return left > 0n ? left : 0n;
  }

  snapshot(): BudgetSnapshot {
    return {
      perCallMaxSompi: this.perCallMaxSompi,
      sessionCapSompi: this.sessionCapSompi,
      spentSompi: this.spentSompi,
      reservedSompi: this.reservedSompi,
      remainingSompi: this.remainingSompi,
    };
  }

  async reserve(amountSompi: bigint, perCallMaxSompi?: bigint): Promise<bigint> {
    return this.#locked(() => {
      if (amountSompi <= 0n) {
        throw new ConfigurationError("quoted price must be a positive integer number of sompi");
      }
      let cap = this.perCallMaxSompi;
      if (perCallMaxSompi !== undefined) {
        if (perCallMaxSompi <= 0n) {
          throw new ConfigurationError("per-call maximum must be a positive integer number of sompi");
        }
        if (perCallMaxSompi < cap) cap = perCallMaxSompi;
      }
      if (amountSompi > cap) {
        throw new PriceCapExceededError(amountSompi, cap);
      }
      if (this.spentSompi + this.reservedSompi + amountSompi > this.sessionCapSompi) {
        throw new BudgetExceededError(amountSompi, this.remainingSompi);
      }
      this.reservedSompi += amountSompi;
      return amountSompi;
    });
  }

  async commit(amountSompi: bigint): Promise<void> {
    await this.#locked(() => {
      if (amountSompi > this.reservedSompi) {
        throw new ConfigurationError("cannot commit more than is reserved");
      }
      this.reservedSompi -= amountSompi;
      this.spentSompi += amountSompi;
    });
  }

  async release(amountSompi: bigint): Promise<void> {
    await this.#locked(() => {
      const released = amountSompi < this.reservedSompi ? amountSompi : this.reservedSompi;
      this.reservedSompi -= released;
    });
  }

  async #locked<T>(fn: () => T): Promise<T> {
    const run = this.#chain.then(fn, fn);
    this.#chain = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }
}
