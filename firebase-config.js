
  // Import the functions you need from the SDKs you need
  import { initializeApp } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-app.js";
  import { getAnalytics } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-analytics.js";
  // TODO: Add SDKs for Firebase products that you want to use
  // https://firebase.google.com/docs/web/setup#available-libraries
  import { getAuth } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-auth.js";
  import { getFirestore } from "https://www.gstatic.com/firebasejs/12.19.0/firebase-firestore.js";  
  // Your web app's Firebase configuration
  // For Firebase JS SDK v7.20.0 and later, measurementId is optional
  const firebaseConfig = {
    apiKey: "AIzaSyDH-OWJY6j45rqUdfCDDzBj6jwRuNyg9_A",
    authDomain: "smart-maps-fsd.firebaseapp.com",
    projectId: "smart-maps-fsd",
    storageBucket: "smart-maps-fsd.firebasestorage.app",
    messagingSenderId: "338864847767",
    appId: "1:338864847767:web:a7e20e22490e92381622d2",
    measurementId: "G-2WJRTQDCWS"
  };

  // Initialize Firebase
  const app = initializeApp(firebaseConfig);
  const analytics = getAnalytics(app);
  const auth = getAuth(app);
  const firestore = getFirestore(app);
  export {app ,analytics, auth, firestore, firebaseConfig};