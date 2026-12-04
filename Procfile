release: flask --app run db upgrade
web: gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker -w 1 --graceful-timeout 5 run:app
