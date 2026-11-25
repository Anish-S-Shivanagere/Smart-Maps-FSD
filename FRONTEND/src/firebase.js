import { initializeApp } from "firebase/app";
import { getAuth } from "firebase/auth";
import { firebaseConfig } from "./firebase-config.js";

const requiredConfig = ["apiKey", "authDomain", "projectId", "appId"];
const missingConfig = requiredConfig.filter(key => !firebaseConfig[key]);

if (missingConfig.length) {
  throw new Error(`Missing Firebase configuration: ${missingConfig.join(", ")}. Set the VITE_FIREBASE_* values in FRONTEND/.env.local.`);
}

export const app = initializeApp(firebaseConfig);
export const auth = getAuth(app);
