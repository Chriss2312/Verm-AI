# 🚀 VeR2 Project Setup

## 📌 Overview
VeR2 is a web-based application consisting of:
- A frontend (`index.html`)
- A Python backend server

This guide explains how to run the project locally.

---

## 📁 Project Structure

```bash
VeR2/
│
├── index.html
│
└── Backend/
    ├── venv/              # Python virtual environment
    ├── app.py             # Main backend server
    └── backend_ai.py      # AI-related logic
```

---

## ⚙️ Backend Setup

Follow these steps to start the backend server:

```bash
# Navigate to backend directory
cd /path/to/VeR2/Backend

# Activate virtual environment
source venv/bin/activate

# Run backend server
python3 app.py
```

---

## 🌐 Frontend Setup

Run a simple HTTP server from the project root directory:

```bash
# Navigate to project root
cd /path/to/VeR2

# Start local server
python3 -m http.server 8000
```

Open your browser and visit:

http://127.0.0.1:8000

---

## 📦 Requirements

- Python 3 installed  
- Virtual environment (`venv`) already created  
- Terminal (VS Code recommended)

---

## ⚠️ Important Notes

- Always activate the virtual environment before running the backend  
- Ensure port 8000 is free  
- If the port is busy, use another:

```bash
python3 -m http.server 8080
```

- Do not modify the Backend/ folder structure to avoid runtime errors  

---

## 🔄 Updates & Maintenance

- Pull the latest changes from the repository regularly  
- Reinstall dependencies if required  
- Restart both backend and frontend after updates  

---

## ✅ Quick Start (TL;DR)

```bash
# Terminal 1 (Backend)
cd Backend
source venv/bin/activate
python3 app.py

# Terminal 2 (Frontend)
cd ..
python3 -m http.server 8000
```

Open 👉 http://127.0.0.1:8000

---

## 📄 License
This project is for educational and development purposes.
