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
import { api } from "@/lib/api";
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
  openAuth: (mode?: AuthMode) => void;
  closeAuth: () => void;
}

const AuthContext = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [ready, setReady] = useState(false);
  const [modal, setModal] = useState<AuthMode | null>(null);
  const qc = useQueryClient();

  /* Cached queries embed the viewer's identity (yourPosition, isCreator,
     portfolio). Without this, signing out and back in as someone else
     flashes the previous account's data from cache — so auth transitions
     drop or refetch everything identity-dependent. */
  const refetchIdentityData = useCallback(() => {
    qc.invalidateQueries({ queryKey: ["market"] });
    qc.invalidateQueries({ queryKey: ["markets"] });
  }, [qc]);

  const channel = useRef<BroadcastChannel | null>(null);
  const identity = useRef<number | null>(null);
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
    }
    setUser(next);
  }, [qc, refetchIdentityData]);

  const refreshUser = useCallback(async () => {
    const request = ++revision.current;
    try {
      const { user } = await api.me();
      if (request === revision.current) applyIdentity(user);
    } catch {
      // A temporary network failure doesn't mean the session expired.
    } finally {
      setReady(true);
    }
  }, [applyIdentity]);

  useEffect(() => {
    void refreshUser();
    const sync = () => { if (!document.hidden) void refreshUser(); };
    const bus = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel("meridian-auth");
    channel.current = bus;
    if (bus) bus.onmessage = refreshUser;
    document.addEventListener("visibilitychange", sync);
    const timer = window.setInterval(sync, 60_000);
    return () => {
      revision.current++;
      document.removeEventListener("visibilitychange", sync);
      window.clearInterval(timer);
      channel.current = null;
      bus?.close();
    };
  }, [refreshUser]);

  const openAuth = useCallback((mode: AuthMode = "login") => setModal(mode), []);
  const closeAuth = useCallback(() => setModal(null), []);

  const changeIdentity = useCallback((next: User | null) => {
    applyIdentity(next);
    setModal(null);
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
    setUser(user);
    // the book was sold back server-side; the cached positions are fiction
    qc.invalidateQueries({ queryKey: ["portfolio"] });
    refetchIdentityData();
  }, [qc, refetchIdentityData]);

  /* fills and settlements change the balance server-side; sync it without
     refetching the whole session */
  const setBalanceCents = useCallback((balanceCents: number) => {
    setUser((u) => (u ? { ...u, balanceCents } : u));
  }, []);

  const value = useMemo(
    () => ({
      user, ready, login, signup, logout, resetAccount,
      setBalanceCents, refreshUser, modal, openAuth, closeAuth,
    }),
    [user, ready, login, signup, logout, resetAccount, setBalanceCents, refreshUser, modal, openAuth, closeAuth],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth outside AuthProvider");
  return ctx;
}
