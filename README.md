# Render-Trading-Bot

This repository will deploy a Trading Bot that is linked to TradingView via Webhook Alerts. Render will host the app itself.


----------------------------------------------------------------------------
README.md:        Notes; 
requirements.txt: Python Packages; 
app.py:    	      Receives alerts, sizes and places orders, end-of-day exit; 
ai_score.py:      Asks Gemini to grade the chart, saves decisions; 
sector.py:        Sector ETF trend sizing; 
guard.py:	        Losing-streak breaker, restart and silence notices; 
sim.py:	          Follows every signal to its end, for all four levels; 
journal.py:	      Records real trades and their results; 
xlsx_report.py:	  Builds the Excel download; 
dashboard.py:    	The website: login, dashboard, settings; 
notify.py:	      Decides what to notify and batches it; 
webpush.py:      	Delivers push notifications to your phone; 
minichart.py:    	Draws the small chart behind "Show Image"; 
icon.png:         App Icon; 
