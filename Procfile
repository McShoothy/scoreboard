release: flask --app run db upgrade
web: gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker -w 1 run:app
