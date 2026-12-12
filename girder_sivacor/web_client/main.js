import './routes';

// Extends and overrides API
import './views/AdminView';
import './views/UserView';
import './views/JobDetailsWidget';

import * as sivacor from './index';

const { registerPluginNamespace } = girder.pluginUtils;

registerPluginNamespace('sivacor', { views: sivacor });
