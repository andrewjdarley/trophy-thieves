## How to set up: 

Create an account and API key at <a href="https://developer.brawlstars.com/">The Brawl Stars dev website</a> and whitelist your IP. 

Find your Brawlstars ID by opening the app and clicking on the profile button. It will be listed beneath your player icon. It should look something like: `#ABCDEFGHIJ`

Clone the repository and create a `.env` file that contains your API key and your player ID

Run `python trophyThieves/crawler.py` as long as you like. You can cancel it at any time and it will save all the data from the last checkpoint

Run the cells in `analysis.ipynb` and it should all work. I can't actually find the environment I used so just install packages as you go. There should be no problems with that.

Good luck!