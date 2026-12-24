"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, SESSION_EXPIRED_EVENT } from "@/lib/api";
import type { User } from "@meridian/contracts";

type AuthMode = "login" | "signup";

interface AuthValue {
  user: User | null;
  ready: boolean;
  login: (body: object) => Promise<void>;
  signup: (body: object) => Promise<void>;
  logout: () => Promise<void>;
  resetAccount: () => Promise<void>;
  setBalanceCents: (balanceCents: number) => void;
  refreshUser: () => Promise<void>;
  modal: AuthMode | null;
  /** why the sign-in dialog opened by itself, when it did */
  authNotice: string;
  /** `notice` says why the visitor is being asked */
  openAuth: (mode?: AuthMode, notice?: string) => void;
  closeAuth: () => void;
}

const AuthContext = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [ready, setReady] = useState(false);
  const [modal, setModal] = useState<AuthMode | null>(null);
  const [authNotice, setAuthNotice] = useState("");
  const qc = useQueryClient();

  /* Cached queries embed the viewer's identity (yourPosition, isCreator,
     portfolio). Without this, signing out and back in as someone else
     flashes the previous account's data from cache — so auth transitions
     drop or refetch everything identity-dependent. */
  const refetchIdentityData = useCallback(() => {
    qc.invalidateQueries({ queryKey: ["market"] });
    qc.invalidateQueries({ queryKey: ["markets"] });
  }, [qc]);

  const refetchHoldings = useCallback(() => {
    for (const key of ["portfolio", "user", "user-positions", "market"]) {
      void qc.invalidateQueries({ queryKey: [key] });
    }
  }, [qc]);

  const channel = useRef<BroadcastChannel | null>(null);
  const identity = useRef<number | null>(null);
  const balance = useRef<number | null>(null);
  const revision = useRef(0);

  const applyIdentity = useCallback((next: User | null) => {
    revision.current++;
    if (identity.current !== (next?.id ?? null)) {
      // Drop viewer-specific data immediately, even if the next fetch fails.
      qc.removeQueries({ queryKey: ["portfolio"] });
      if (identity.current !== null) {
        void qc.resetQueries({ queryKey: ["market"] });
        void qc.resetQueries({ queryKey: ["markets"] });
      } else {
        refetchIdentityData();
      }
      identity.current = next?.id ?? null;
      setModal(null);
    } else if (next && next.balanceCents !== balance.current) {
      // Traded, paid out or reset somewhere else (another tab, a settlement):
      // the page must not contradict the balance in the header.
      refetchHoldings();
    }
    balance.current = next?.balanceCents ?? null;
    setUser(next);
  }, [qc, refetchIdentityData, refetchHoldings]);

  const known = useRef(false);
  const retry = useRef<ReturnType<typeof setTimeout> | null>(null);
  const refreshRef = useRef<() => Promise<void>>(async () => {});

  const refreshUser = useCallback(async () => {
    const request = ++revision.current;
    try {
      const { user } = await api.me();
      if (request === revision.current) applyIdentity(user);
      known.current = true;
    } catch {
      // A temporary network failure doesn't mean the session expired. Until
      // the first answer, though, a signed-in visitor looks signed out: ask
      // again soon instead of waiting for the next minute's check.
      if (!known.current) {
        if (retry.current) clearTimeout(retry.current);
        retry.current = setTimeout(() => void refreshRef.current(), 3_000);
      }
    } finally {
      setReady(true);
    }
  }, [applyIdentity]);

  useEffect(() => {
    refreshRef.current = refreshUser;
    void refreshUser();
    /* a signed-in call came back 401: check, and ask for a new sign-in here
       rather than leave a page whose every button fails */
    const expired = async () => {
      const wasSignedIn = identity.current !== null;
      await refreshUser();
      if (wasSignedIn && identity.current === null) {
        setAuthNotice("Your session has ended. Sign in again to carry on.");
        setModal("login");
      }
    };
    window.addEventListener(SESSION_EXPIRED_EVENT, expired);
    const sync = () => { if (!document.hidden) void refreshUser(); };
    const bus = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel("meridian-auth");
    channel.current = bus;
    if (bus) bus.onmessage = refreshUser;
    document.addEventListener("visibilitychange", sync);
    const timer = window.setInterval(sync, 60_000);
    return () => {
      revision.current++;
      if (retry.current) clearTimeout(retry.current);
      window.removeEventListener(SESSION_EXPIRED_EVENT, expired);
      document.removeEventListener("visibilitychange", sync);
      window.clearInterval(timer);
      channel.current = null;
      bus?.close();
    };
  }, [refreshUser]);

  const openAuth = useCallback((mode: AuthMode = "login", notice = "") => {
    setAuthNotice(notice);
    setModal(mode);
  }, []);
  const closeAuth = useCallback(() => {
    setModal(null);
    setAuthNotice("");
  }, []);

  const changeIdentity = useCallback((next: User | null) => {
    applyIdentity(next);
    setModal(null);
    setAuthNotice("");
    channel.current?.postMessage("refresh");
  }, [applyIdentity]);

  const login = useCallback(async (body: object) => {
    changeIdentity((await api.login(body)).user);
  }, [changeIdentity]);

  const signup = useCallback(async (body: object) => {
    changeIdentity((await api.signup(body)).user);
  }, [changeIdentity]);

  const logout = useCallback(async () => {
    await api.logout();
    changeIdentity(null);
  }, [changeIdentity]);

  const resetAccount = useCallback(async () => {
    const { user } = await api.resetAccount();
    if (identity.current !== user?.id) return;
    revision.current++;
    balance.current = user?.balanceCents ?? null;
    setUser(user);
    // the book was sold back server-side; the cached positions are fiction
    refetchHoldings();
    refetchIdentityData();
  }, [refetchHoldings, refetchIdentityData]);

  /* fills and settlements change the balance server-side; sync it without
     refetching the whole session */
  const setBalanceCents = useCallback((balanceCents: number) => {
    revision.current++; // a session read already on its way is older than this
    balance.current = balanceCents;
    setUser((u) => (u ? { ...u, balanceCents } : u));
  }, []);

  const value = useMemo(
    () => ({
      user, ready, login, signup, logout, resetAccount,
      setBalanceCents, refreshUser, modal, authNotice, openAuth, closeAuth,
    }),
    [user, ready, login, signup, logout, resetAccount, setBalanceCents, refreshUser, modal, authNotice, openAuth, closeAuth],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth outside AuthProvider");
  return ctx;
}
